from __future__ import annotations

import argparse
import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path

from local_live import LiveStore

SPEC = importlib.util.spec_from_file_location("live_render", Path(__file__).with_name("local-live-render.py"))
assert SPEC is not None and SPEC.loader is not None
RENDER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = RENDER
SPEC.loader.exec_module(RENDER)
LiveApp = RENDER.make_app()


def fixture() -> bytes:
    return (
        "======== cloud 1 · plan (cloud-model, cloud) · first · 10:00:00\n"
        "--- user: Make a screen\n--- reply:\nA plan\n"
        "--- end: stop, 100 tokens in (10 cached), 20 out, 1234 ms\n"
        "======== request 2 · section · repair · 10:00:02 · prompt 200 chars · up to 512 tokens\n"
        "--- system: You write Vera\n--- user: Fix the code\n--- problem:\n"
        "Unknown function ui.nope\n--- reply:\n"
        + "\n".join(f"line {i}: " + "длинная строка 世界 [bold] " * 7 for i in range(60))
        + "\n--- end: stop, 200 tokens in (100 kept, prefill 300 ms), 120 out (1000 ms, 120.0 tok/s)\n"
    ).encode()


class InterfaceTests(unittest.IsolatedAsyncioTestCase):
    def app(self, data: bytes | None = None):
        store = LiveStore()
        store.feed(data if data is not None else fixture())
        args = argparse.Namespace(replay=None, hdc=None, all=False)
        return LiveApp(args, store)

    async def test_resize_reflows_and_keeps_text(self) -> None:
        from textual.widgets import Static

        app = self.app()
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            body = app.query_one("#body", Static)
            original = body.visual
            wide_height = body.size.height
            for width, height in ((80, 28), (40, 20), (140, 40), (24, 12), (100, 30)):
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                self.assertEqual(body.visual, original)
                pane = app.query_one("#content-scroll")
                self.assertGreater(pane.size.width, 0)
                self.assertLessEqual(pane.region.right, width)
                self.assertEqual(app.screen.has_class("narrow"), width < 90)
                if width == 40:
                    self.assertGreater(body.size.height, wide_height)
                self.assertAlmostEqual(pane.scroll_y, pane.max_scroll_y, delta=1)
                strips = body.render_lines(body.region.at_offset((0, 0)))
                self.assertTrue(all(strip.cell_length <= body.size.width for strip in strips))

    async def test_history_views_search_and_follow(self) -> None:
        from textual.widgets import Input, Tabs

        app = self.app()
        async with app.run_test(size=(80, 28)) as pilot:
            await pilot.pause()
            self.assertEqual(app.selected, 2)
            await pilot.press("[")
            self.assertEqual(app.selected, 1)
            self.assertFalse(app.following)
            await pilot.press("h")
            await pilot.pause()
            self.assertTrue(app.screen.has_class("history-open"))
            await pilot.press("escape", "3")
            await pilot.pause()
            self.assertEqual(app.view, "problem")
            await pilot.press("f", "1", "/")
            await pilot.pause()
            self.assertEqual(app.selected, 2)
            search = app.query_one("#search", Input)
            search.value = "line 45"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            self.assertFalse(app.tail_output)
            self.assertGreater(app.query_one("#content-scroll").scroll_y, 0)
            await pilot.press("escape", "f", "4")
            await pilot.pause()
            self.assertEqual(app.query_one("#tabs", Tabs).active, "metrics-tab")
            self.assertEqual(app.view, "metrics")
            self.assertIn("120.0 tok/s", app._body_key[2])

    async def test_partial_stream_and_hold_preserves_scroll(self) -> None:
        app = self.app(fixture().split(b"--- end: stop, 200")[0])
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            pane = app.query_one("#content-scroll")
            app.hold_output()
            pane.scroll_home(animate=False)
            await pilot.pause()
            app.store.feed("partial кириллица".encode())
            app.tick()
            await pilot.pause()
            self.assertEqual(pane.scroll_y, 0)
            self.assertIn("partial кириллица", app._body_key[2])
            await pilot.press("f")
            await pilot.pause()
            self.assertGreater(pane.scroll_y, 0)
            app.store.feed("\n======== request 3 · chat · first · 10:00:03\n--- reply:\nnext".encode())
            app.tick()
            await pilot.pause()
            self.assertEqual(app.selected, 3)
            self.assertIn("next", app._body_key[2])

    async def test_hold_keeps_request_when_next_one_arrives(self) -> None:
        app = self.app()
        async with app.run_test() as pilot:
            await pilot.pause()
            app.hold_output()
            app.store.feed("======== request 3 · chat · first · 10:00:03\n--- reply:\nnext".encode())
            app.tick()
            await pilot.pause()
            self.assertEqual(app.selected, 2)
            self.assertFalse(app.following)
            await pilot.press("f")
            await pilot.pause()
            self.assertEqual(app.selected, 3)

    async def test_eviction_with_history_focus_does_not_loop(self) -> None:
        app = self.app()
        app.store.max_requests = 2
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#requests").focus()
            for identity in range(3, 9):
                app.store.feed(f"======== request {identity} · chat · first · 10:00:03\n--- reply:\nnext\n".encode())
                app.tick()
                await pilot.pause()
                self.assertEqual(app.selected, identity)
                self.assertTrue(app.following)
                self.assertEqual(len(app._options), 2)

    async def test_empty_and_failed_source(self) -> None:
        app = self.app(b"")
        async with app.run_test(size=(40, 15)) as pilot:
            await pilot.pause()
            self.assertIsNone(app.selected)
            app.store.set_connection("Disconnected; no phone")
            app.tick()
            await pilot.press("h", "escape", "f", "?", "escape")
            await pilot.pause()
            self.assertEqual(app.store.connection, "Disconnected; no phone")

    async def test_source_task_is_cancelled_on_exit(self) -> None:
        app = self.app()
        stopped = asyncio.Event()

        async def source() -> None:
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        app.read_source = source
        async with app.run_test() as pilot:
            await pilot.pause()
        self.assertTrue(stopped.is_set())


if __name__ == "__main__":
    unittest.main()
