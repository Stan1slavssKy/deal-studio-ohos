from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from typing import cast

from rich.text import Text

from local_live import LiveStore, sanitize
from vera_syntax import SYNTAX_DARK, syntax_background, syntax_color, ui_color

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


def json_event(identity: str, event: str, **fields: object) -> bytes:
    return (json.dumps({"id": identity, "event": event, **fields}, ensure_ascii=False) + "\n").encode()


def json_begin(identity: str = "live-cloud-1", source: str = "cloud") -> bytes:
    return json_event(
        identity, "begin", source=source, kind="program rewrite", model=f"{source}-model",
        turn="first", time="10:00:00", prompt='function prompt() { return "世界"; }',
    )


def assembled_source(identity: str, source: str, code: str, complete: bool = True) -> bytes:
    data = (
        json_event(identity, "begin", source=source, kind="assembled source", time="10:00:01",
                   model="", turn="", prompt="")
        + json_event(identity, "delta", channel="content", text=code)
    )
    return data + json_event(identity, "end", finish="stop") if complete else data


class InterfaceTests(unittest.IsolatedAsyncioTestCase):
    def app(self, data: bytes | None = None):
        store = LiveStore()
        store.feed(data if data is not None else fixture())
        args = argparse.Namespace(replay=None, hdc=None, all=False)
        app = LiveApp(args, store)
        app.view = "reply"
        return app

    async def test_true_default_code_explains_missing_artifact_not_json_or_patch(self) -> None:
        from textual.widgets import Static, Tab, Tabs

        payloads = ('{"code":"function view() { return 1; }"}',
                    '<<<<<<< SEARCH\nreturn 1;\n=======\nreturn 2;\n>>>>>>> REPLACE')
        for payload in payloads:
            store = LiveStore()
            store.feed(json_begin() + json_event("live-cloud-1", "delta", channel="content", text=payload))
            app = LiveApp(argparse.Namespace(replay=None, hdc=None, all=False), store)
            self.assertEqual(app.view, "code")
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                self.assertEqual(app.view, "code")
                self.assertEqual(app.query_one("#tabs", Tabs).active, "code")
                self.assertEqual(app.query_one("#tabs", Tabs).query(Tab).first().id, "code")
                text = cast(Text, app.query_one("#body", Static).content)
                self.assertIn("No assembled source recorded yet. Generate or refine", text.plain)
                self.assertIn("updated phone", text.plain)
                self.assertNotIn(payload, text.plain)
                self.assertFalse(text.spans)
                await pilot.press("1")
                await pilot.pause()
                self.assertEqual(app.view, "reply")
                self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, payload)
                await pilot.press("7")
                await pilot.pause()
                self.assertEqual(app.view, "code")
                self.assertIn("No assembled source", cast(Text, app.query_one("#body", Static).content).plain)

    async def test_final_source_autoselection_displays_real_raw_compiled_program(self) -> None:
        from textual.widgets import Static, Tabs

        source = (Path(__file__).resolve().parents[1] / "docs/examples/shanghai-layover.vera").read_text()
        store = LiveStore()
        store.feed(json_begin() + json_event("live-cloud-1", "delta", channel="content", text='{"parts":[]}'))
        app = LiveApp(argparse.Namespace(replay=None, hdc=None, all=False), store)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            store.feed(assembled_source("source-cloud-1", "cloud", source))
            app.tick()
            await self.wait_for_ui_settled(app)
            self.assertEqual(app.selected, 2)
            self.assertEqual(app.request().kind, "assembled source")
            self.assertEqual(app.view, "code")
            self.assertEqual(app.query_one("#tabs", Tabs).active, "code")
            text = cast(Text, app.query_one("#body", Static).content)
            self.assertEqual(text.plain, source)
            self.assertTrue(text.spans)
            self.assertEqual(app._syntax_context[4], "program")
            self.assertIsNone(app.request().model)
            self.assertEqual(app.request().prompt, "")
            self.assertIsNone(app.request().output_tokens)
            title = cast(Text, app.query_one("#request-title", Static).content).plain
            self.assertIn("final source marker", title)
            self.assertNotIn("model not recorded", title)
            metrics = str(app.query_one("#metrics", Static).content)
            self.assertIn("FINAL SOURCE MARKER", metrics)
            self.assertNotIn("OUT", metrics)
            self.assertNotIn("tok/s", metrics)
            self.assertNotIn("generation in progress", str(app.query_one("#notice", Static).content))
            self.assert_line_numbers(app)
            await pilot.press("4")
            await pilot.pause()
            metrics = cast(Text, app.query_one("#body", Static).content).plain
            self.assertIn("not a model request", metrics)
            self.assertNotIn("Input tokens:", metrics)
            await pilot.press("1")
            await self.wait_for_ui_settled(app)
            self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, source)
            self.assertTrue(cast(Text, app.query_one("#body", Static).content).spans)
            await pilot.press("[")
            await pilot.pause()
            self.assertEqual(app.selected, 1)
            self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, '{"parts":[]}')
            await pilot.press("7")
            await pilot.pause()
            self.assertIn("No assembled source", cast(Text, app.query_one("#body", Static).content).plain)

    async def test_code_source_and_sequence_isolation_with_held_selection(self) -> None:
        from textual.widgets import Static

        app = self.app(b"")
        app.view = "code"
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            for provider in ("cloud", "local", "server"):
                identity = f"model-{provider}-1"
                app.store.feed(json_begin(identity, provider))
                app.tick()
                await pilot.pause()
                self.assertIn("No assembled source", cast(Text, app.query_one("#body", Static).content).plain)
                before = app.selected
                first = f'function {provider}_first() {{ return "世界"; }}'
                app.store.feed(assembled_source(f"source-{provider}-1", provider, first))
                app.tick()
                await pilot.pause()
                artifact_sequence = app.selected
                self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, first)
                app.store.feed(json_begin(f"model-{provider}-2", provider))
                app.tick()
                await pilot.pause()
                self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, first)
                self.assertIn("last accepted source; generation in progress",
                              str(app.query_one("#notice", Static).content))
                held = app.selected
                app.hold_output()
                second = f'function {provider}_second() {{ return 2; }}'
                app.store.feed(assembled_source(f"source-{provider}-2", provider, second))
                app.store.set_connection(f"Connected; mode={provider}")
                app.tick()
                await pilot.pause()
                self.assertEqual(app.selected, held)
                self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, first)
                app.select_option(str(before))
                await pilot.pause()
                self.assertIn("No assembled source", cast(Text, app.query_one("#body", Static).content).plain)
                app.select_option(str(artifact_sequence))
                await pilot.pause()
                self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, first)
                self.assertNotIn("generation in progress", str(app.query_one("#notice", Static).content))
                await pilot.press("f")
                await pilot.pause()
                self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, second)
                self.assertTrue(app.following)
            app.store.feed(json_event("not-an-artifact", "begin", source="server", kind="Assembled source",
                                      model="", turn="", time="10:00:02", prompt=""))
            app.store.feed(json_event("not-an-artifact", "delta", channel="content", text="not final source"))
            app.tick()
            await pilot.pause()
            self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, second)

    async def test_code_stream_search_unicode_resize_themes_and_hold(self) -> None:
        from textual.selection import SELECT_ALL
        from textual.widgets import Input, Static

        identity = "source-local-1"
        raw = '\x1b[31mimport * as ui from "std/ui"\x1b[0m\n' + '\n'.join(
            f'function row_{i}() {{\n\treturn ui.Text("世界 é 𐐀 row {i} [bold] ' + '長い ' * 12 + '");\n}'
            for i in range(40)
        )
        app = self.app(assembled_source(identity, "local", raw, complete=False))
        app.view = "code"
        async with app.run_test(size=(140, 40)) as pilot:
            await self.wait_for_ui_settled(app)
            body = app.query_one("#body", Static)
            pane = app.query_one("#content-scroll")
            expected = sanitize(raw).expandtabs(4)
            self.assertEqual(cast(Text, body.content).plain, expected)
            self.assertTrue(cast(Text, body.content).spans)
            self.assertEqual(app._syntax_context[4], "program")
            self.assertIn("final source marker", cast(Text, app.query_one("#request-title", Static).content).plain)
            self.assertNotIn("on-device model", cast(Text, app.query_one("#request-title", Static).content).plain)
            for width, height in ((80, 28), (40, 20), (24, 12), (140, 40)):
                await pilot.resize_terminal(width, height)
                await self.wait_for_ui_settled(app)
                self.assertEqual(cast(Text, body.content).plain, expected)
                self.assert_line_numbers(app)
                self.assertLessEqual(pane.region.right, width)
                self.assertAlmostEqual(pane.scroll_y, pane.max_scroll_y, delta=1)
            await pilot.press("/")
            app.query_one("#search", Input).value = "row 25"
            await pilot.pause()
            await pilot.press("enter", "escape")
            await self.wait_for_ui_settled(app)
            self.assertFalse(app.following)
            scroll = pane.scroll_y
            self.assertGreater(scroll, 0)
            app.screen.selections = {body: SELECT_ALL}
            for dark in (False, True):
                await pilot.press("t")
                await self.wait_for_ui_settled(app)
                self.assert_theme_colors(app, dark)
                self.assertEqual(cast(Text, body.content).plain, expected)
                self.assertIn(syntax_color("keyword", dark=dark), [str(span.style) for span in cast(Text, body.content).spans])
                self.assertEqual(str(cast(Text, body.content).spans[-1].style), app.search_style)
                self.assertEqual(app.screen.get_selected_text(), expected.rstrip("\n"))
                self.assertEqual(pane.scroll_y, scroll)
                self.assert_line_numbers(app)
            await pilot.press("s")
            await self.wait_for_ui_settled(app)
            self.assertTrue(all(str(span.style) == app.search_style for span in cast(Text, body.content).spans))
            await pilot.press("s")
            pane.scroll_home(animate=False)
            app.store.feed(json_event(identity, "delta", channel="content", text='\nfunction next() { return false; }'))
            app.tick()
            await self.wait_for_ui_settled(app)
            self.assertEqual(pane.scroll_y, 0)
            self.assertTrue(cast(Text, body.content).plain.endswith('function next() { return false; }'))
            app.store.feed(json_event(identity, "end", finish="stop"))
            app.tick()
            await pilot.press("f")
            await self.wait_for_ui_settled(app)
            self.assertAlmostEqual(pane.scroll_y, pane.max_scroll_y, delta=1)
            self.assert_line_numbers(app)

    async def test_code_artifact_revision_invalidates_worker_with_same_selected_request(self) -> None:
        from unittest.mock import patch

        from local_live_syntax import reply_text
        from textual.widgets import Static

        original = 'function first() { return 1; }\n' + ' ' * 9000
        app = self.app(assembled_source("source-cloud-1", "cloud", original, complete=False) + json_begin())
        app.view = "code"
        jobs: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()
        calls: list[tuple[str, str, bool]] = []

        async def delayed_render(function, clean, kind, dark):
            calls.append((clean, kind, dark))
            release = asyncio.get_running_loop().create_future()
            jobs.put_nowait(release)
            await release
            return function(clean, kind, dark)

        with patch.object(RENDER.asyncio, "to_thread", side_effect=delayed_render):
            async with app.run_test(size=(100, 30)) as pilot:
                release = await asyncio.wait_for(jobs.get(), 5)
                body = app.query_one("#body", Static)
                selected = app.selected
                artifact = app.code_artifact(app.request())
                self.assertEqual(app.request().kind, "program rewrite")
                replacement = 'function accepted() { return "世界"; }\n' + ' ' * 9000
                artifact.reply = replacement
                app.store.revision += 1
                app.tick()
                self.assertEqual(app.selected, selected)
                self.assertEqual(cast(Text, body.content).plain, replacement)
                release.set_result(None)
                release = await asyncio.wait_for(jobs.get(), 5)
                self.assertFalse(cast(Text, body.content).spans)
                release.set_result(None)
                await asyncio.wait_for(app._syntax_task, 5)
                self.assertEqual(cast(Text, body.content).spans, reply_text(replacement, "program").spans)
                app.store.feed(json_event("source-cloud-1", "delta", channel="content", text="\nreturn true;"))
                app.tick()
                release = await asyncio.wait_for(jobs.get(), 5)
                self.assertEqual(app.selected, selected)
                self.assertTrue(cast(Text, body.content).plain.endswith("return true;"))
                self.assertTrue(cast(Text, body.content).spans)
                await pilot.press("t")
                release.set_result(None)
                release = await asyncio.wait_for(jobs.get(), 5)
                self.assertFalse(cast(Text, body.content).spans)
                release.set_result(None)
                await asyncio.wait_for(app._syntax_task, 5)
                latest = sanitize(artifact.reply).expandtabs(4)
                self.assertEqual(cast(Text, body.content).spans, reply_text(latest, "program", False).spans)
                self.assertTrue(all(kind == "program" for _, kind, _ in calls))
                self.assertEqual([dark for _, _, dark in calls], [True, True, True, False])
                await pilot.press("1")
                await pilot.pause()
                self.assertEqual(cast(Text, body.content).plain, "Waiting for output…")
                self.assertFalse(cast(Text, body.content).spans)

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
                await asyncio.wait_for(app.screen.wait_for_refresh(), 5)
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

    async def test_code_reply_resize_search_and_syntax_toggle(self) -> None:
        from textual.widgets import Input, Static

        source = '\x1b[31mimport * as ui from "std/ui"\x1b[0m\n' + '\n'.join(
            f'function c_row_{i}() {{\n\treturn ui.Text("世界 𐐀 row {i} [bold]");\n}}' for i in range(35)
        )
        data = (
            '======== request 1 · program rewrite · first · 10:00:00\n'
            '--- user: function prompt() { return 1; }\n'
            '--- problem:\nfunction bad() { return false; }\n--- reply:\n' + source
        ).encode()
        app = self.app(data)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            body = app.query_one("#body", Static)
            text = cast(Text, body.content)
            visible = sanitize(app.request().reply).expandtabs(4)
            self.assertEqual(text.plain, visible)
            self.assertTrue(text.spans)
            self.assertIn(syntax_color("keyword", dark=True), [str(span.style) for span in text.spans])
            original = body.visual
            for width, height in ((80, 28), (40, 20), (140, 40), (24, 12)):
                await pilot.resize_terminal(width, height)
                await asyncio.wait_for(app.screen.wait_for_refresh(), 5)
                self.assertEqual(body.visual, original)
                self.assertEqual(cast(Text, body.content).plain, visible)
                pane = app.query_one("#content-scroll")
                self.assertLessEqual(pane.region.right, width)
                self.assertAlmostEqual(pane.scroll_y, pane.max_scroll_y, delta=1)
            await pilot.resize_terminal(100, 30)
            await pilot.press("/")
            app.query_one("#search", Input).value = "return"
            await pilot.pause()
            text = cast(Text, body.content)
            self.assertEqual(text.plain, visible)
            self.assertEqual(str(text.spans[-1].style), app.search_style)
            self.assertEqual(visible[text.spans[-1].start:text.spans[-1].end], "return")
            await pilot.press("escape", "s")
            await pilot.pause()
            self.assertFalse(app.syntax_enabled)
            text = cast(Text, body.content)
            self.assertEqual(text.plain, visible)
            self.assertTrue(all(str(span.style) == app.search_style for span in text.spans))
            self.assertIn("SYNTAX OFF", cast(Text, app.query_one("#masthead", Static).content).plain)
            await pilot.press("/")
            app.query_one("#search", Input).value = ""
            await pilot.press("escape", "s")
            for view in ("2", "3", "4"):
                await pilot.press(view)
                await pilot.pause()
                text = cast(Text, body.content)
                self.assertFalse(any(str(span.style) in SYNTAX_DARK.values() for span in text.spans))
            await pilot.press("1")
            await pilot.pause()
            self.assertTrue(cast(Text, body.content).spans)

    async def test_actual_header_kinds_and_widget_fences(self) -> None:
        from textual.widgets import Static

        raw = 'function view() { return 42; }'
        patch = '<<<<<<< SEARCH\nreturn 1;\n=======\nreturn 2;\n>>>>>>> REPLACE'
        cases = [
            ("program rewrite", raw, True),
            ("program edit", patch, True),
            ("program edit", raw, True),
            ("section", '<view>\nlet n = 1;\n</view>', True),
            ("widget", '```\nfunction widget() { return 1; }\n```', True),
            ("widget", '```vera\nfunction widget() { return 1; }\n```', True),
            ("catalogue holes", '{"code":"function view() { return 1; }"}', False),
        ]
        cases.extend((kind, raw, False) for kind in ("catalogue holes", "chat", "plan", "UI needs"))
        cases.extend((kind, '```vera\n' + raw + '\n```', True) for kind in ("chat", "plan", "UI needs"))
        cases.extend(
            ("widget", f'```{label}\n{body}\n```', False)
            for label in ("json", "text", "python", "typescript")
            for body in (raw, '{"code":"function widget() {}"}')
        )
        app = self.app(b"")
        async with app.run_test(size=(100, 30)) as pilot:
            for sequence, (kind, source, colored) in enumerate(cases, 1):
                with self.subTest(kind=kind, source=source):
                    app.store.feed((
                        f'======== request {sequence} · {kind} · first · 10:00:00\n'
                        f'--- reply:\n{source}\n--- end: stop\n'
                    ).encode())
                    app.tick()
                    await pilot.pause()
                    self.assertEqual(app.request().kind, kind)
                    text = cast(Text, app.query_one("#body", Static).content)
                    self.assertEqual(text.plain, sanitize(app.request().reply).expandtabs(4))
                    self.assertEqual(bool(text.spans), colored)

    async def test_large_syntax_worker_coalesces_and_rejects_stale_results(self) -> None:
        from unittest.mock import patch

        import local_live_syntax
        from textual.widgets import Static

        source = 'function view() { return "' + 'x' * 9000
        app = self.app(('======== request 1 · program rewrite · first · 10:00:00\n--- reply:\n' + source).encode())
        began = asyncio.Event()
        release = asyncio.Event()
        calls: list[str] = []

        async def render(function, clean, kind, dark):
            calls.append(clean)
            began.set()
            await release.wait()
            return function(clean, kind, dark)

        with patch.object(RENDER.asyncio, "to_thread", side_effect=render):
            async with app.run_test(size=(100, 30)) as pilot:
                await asyncio.wait_for(began.wait(), 2)
                task = app._syntax_task
                for suffix in ("one", "two", "three"):
                    app.store.feed(suffix.encode())
                    app.tick()
                self.assertIs(app._syntax_task, task)
                self.assertEqual(len(calls), 1)
                await pilot.press("s")
                release.set()
                await pilot.pause()
                self.assertFalse(cast(Text, app.query_one("#body", Static).content).spans)
                self.assertEqual(len(calls), 1)
                await pilot.press("s")
                await pilot.pause()
                self.assertEqual(len(calls), 2)
                self.assertTrue(calls[-1].endswith("onetwothree"))
                text = cast(Text, app.query_one("#body", Static).content)
                self.assertEqual(text.plain, sanitize(app.request().reply).expandtabs(4))
                self.assertEqual(text.spans, local_live_syntax.reply_text(text.plain, "program rewrite", app.dark_mode).spans)

    async def test_slow_worker_publishes_prefix_during_continuous_stream(self) -> None:
        from unittest.mock import patch

        from textual.widgets import Static

        source = 'function view() { return 1; }\n' + ' ' * 9000 + 'return'
        data = (
            '======== request 1 · chat · first · 10:00:00\n--- reply:\nEarlier prose\n'
            '======== request 2 · program rewrite · first · 10:00:01\n--- reply:\n' + source
        ).encode()
        app = self.app(data)
        jobs: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()
        snapshots = []

        async def slow_render(function, clean, kind, dark):
            snapshots.append(clean)
            release = asyncio.get_running_loop().create_future()
            jobs.put_nowait(release)
            await release
            return function(clean, kind, dark)

        with patch.object(RENDER.asyncio, "to_thread", side_effect=slow_render):
            async with app.run_test(size=(100, 30)) as pilot:
                body = app.query_one("#body", Static)
                release = await asyncio.wait_for(jobs.get(), 5)
                worker = app._syntax_task
                for suffix in ('Value;', '\nreturn 12', '.5;', '\nreturn "partial', ' more";'):
                    app.store.feed(suffix.encode())
                    app.tick()
                    latest = sanitize(app.request().reply).expandtabs(4)
                    self.assertEqual(cast(Text, body.content).plain, latest)
                    release.set_result(None)
                    release = await asyncio.wait_for(jobs.get(), 5)
                    text = cast(Text, body.content)
                    self.assertEqual(text.plain, latest)
                    self.assertTrue(text.spans)
                    self.assertEqual(str(text.spans[0].style), syntax_color("keyword", dark=True))
                    boundary = snapshots[-2].rfind("\n") + 1
                    self.assertTrue(all(span.end <= boundary and span.end < len(snapshots[-2]) for span in text.spans))
                    app.store.feed(b" ")
                    app.tick()
                    text = cast(Text, body.content)
                    self.assertTrue(text.spans)
                    self.assertEqual(text.plain, sanitize(app.request().reply).expandtabs(4))
                    self.assertIs(app._syntax_task, worker)
                app.search_term = "return"
                app.render_detail()
                release.set_result(None)
                release = await asyncio.wait_for(jobs.get(), 5)
                text = cast(Text, body.content)
                self.assertEqual(str(text.spans[-1].style), app.search_style)
                app.search_term = ""
                app.render_detail()
                app.action_previous()
                self.assertFalse(cast(Text, body.content).spans)
                app.action_next()
                self.assertFalse(cast(Text, body.content).spans)
                release.set_result(None)
                release = await asyncio.wait_for(jobs.get(), 5)
                self.assertFalse(cast(Text, body.content).spans)
                app.action_view("prompt")
                await pilot.pause()
                release.set_result(None)
                await asyncio.wait_for(worker, 5)
                self.assertEqual(app.view, "prompt")
                self.assertFalse(cast(Text, body.content).spans)
                app.action_view("reply")
                release = await asyncio.wait_for(jobs.get(), 5)
                app.request().reply = 'function replaced() { return false; }\n' + ' ' * 9000
                app.store.revision += 1
                app.tick()
                release.set_result(None)
                release = await asyncio.wait_for(jobs.get(), 5)
                self.assertFalse(cast(Text, body.content).spans)
                self.assertEqual(cast(Text, body.content).plain, app.request().reply)
                worker = app._syntax_task
                release.set_result(None)
                await asyncio.wait_for(worker, 5)
                self.assertTrue(cast(Text, body.content).spans)
                self.assertEqual(cast(Text, body.content).plain, app.request().reply)

    async def wait_for_ui_settled(self, app) -> None:
        async def settle() -> None:
            widgets = [app.query_one(selector) for selector in (
                "#body", "#line-numbers", "#source-row", "#content-scroll",
            )]
            previous = None
            while True:
                worker = app._syntax_task
                if worker is not None:
                    await asyncio.shield(worker)
                await asyncio.gather(app.wait_for_refresh(), *(widget.wait_for_refresh() for widget in widgets))
                await app.screen.wait_for_refresh()
                current = (
                    app._body_key, app._line_number_key,
                    tuple((widget.region, widget.virtual_size) for widget in widgets),
                    tuple(widget.visual for widget in widgets[:2]),
                )
                if (
                    current == previous
                    and app._syntax_task is worker
                    and app._syntax_pending is None
                    and not any(widget._layout_required or widget._scroll_required or widget._repaint_required
                                for widget in [app.screen, *widgets])
                ):
                    return
                previous = current

        await asyncio.wait_for(settle(), 10)

    def assert_line_numbers(self, app) -> None:
        from textual.content import Content
        from textual.style import Style
        from textual.visual import RenderOptions
        from textual.widgets import Static

        body = app.query_one("#body", Static)
        gutter = app.query_one("#line-numbers", Static)
        content = cast(Content, body.visual).without_spans

        def get_style(value: str | Style) -> Style:
            return Style.parse(value) if isinstance(value, str) else value

        options = RenderOptions(get_style, body.styles)
        expected = []
        for number, line in enumerate(content.split(allow_blank=True), 1):
            expected.append(str(number))
            expected.extend("" for _ in line.render_strips(body.size.width, None, Style(), options)[1:])
        self.assertEqual(str(gutter.content), "\n".join(expected))
        rendered = cast(Content, gutter.visual).render_strips(
            gutter.size.width, None, Style(), RenderOptions(get_style, gutter.styles)
        )
        self.assertEqual([strip.text.strip() for strip in rendered], expected)
        self.assertEqual(gutter.size.height, body.size.height)
        self.assertEqual(gutter.region.y, body.region.y)
        self.assertEqual(body.region.x, gutter.region.right)
        self.assertFalse(gutter.allow_select)
        self.assertTrue(body.allow_select)

    async def test_line_numbers_follow_unicode_wrapping_and_resize(self) -> None:
        from textual.widgets import Static

        app = self.app()
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            body = app.query_one("#body", Static)
            original = cast(Text, body.content).plain
            self.assert_line_numbers(app)
            self.assertIn("\n\n", str(app.query_one("#line-numbers", Static).content))
            for width, height in ((80, 28), (40, 20), (24, 12), (140, 40)):
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                self.assert_line_numbers(app)
                self.assertEqual(cast(Text, body.content).plain, original)
                pane = app.query_one("#content-scroll")
                self.assertAlmostEqual(pane.scroll_y, pane.max_scroll_y, delta=1)
            await pilot.press("h")
            await pilot.resize_terminal(40, 20)
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assert_line_numbers(app)

    async def test_line_numbers_blank_lines_streaming_and_digit_growth(self) -> None:
        from textual.widgets import Static

        app = self.app("======== request 1 · program rewrite · first · 10:00:00\n--- reply:\nfirst".encode())
        async with app.run_test(size=(80, 28)) as pilot:
            await self.wait_for_ui_settled(app)
            for source in (
                "", "first\n", "first\n\n", "世界 e\u0301 𐐀 " * 30 + "\n\nlast", "\n" * 8, "\n" * 9, "\n" * 99,
                'function view() { return 1; }\n' + "x" * 8200 + "\n" * 99, "\n" * 9, "\n" * 99,
            ):
                with self.subTest(source=source):
                    app.request().reply = source
                    app.store.revision += 1
                    app.tick()
                    await self.wait_for_ui_settled(app)
                    self.assert_line_numbers(app)
                    gutter = app.query_one("#line-numbers", Static)
                    visible = cast(Text, app.query_one("#body", Static).content).plain
                    self.assertEqual(gutter.outer_size.width, max(3, len(str(visible.count("\n") + 1)) + 1))
            app.hold_output()
            pane = app.query_one("#content-scroll")
            pane.scroll_home(animate=False)
            app.store.feed("partial кириллица".encode())
            app.tick()
            await self.wait_for_ui_settled(app)
            self.assert_line_numbers(app)
            self.assertEqual(pane.scroll_y, 0)
            self.assertTrue(cast(Text, app.query_one("#body", Static).content).plain.endswith("partial кириллица"))
            await pilot.press("f")
            await self.wait_for_ui_settled(app)
            self.assertAlmostEqual(pane.scroll_y, pane.max_scroll_y, delta=1)

    async def test_line_numbers_do_not_enter_selection_or_search(self) -> None:
        from textual.content import Content
        from textual.selection import SELECT_ALL
        from textual.widgets import Input, Static

        app = self.app()
        async with app.run_test(size=(80, 28)) as pilot:
            await pilot.pause()
            body = app.query_one("#body", Static)
            original = cast(Text, body.content).plain
            app.screen.selections = {body: SELECT_ALL}
            self.assertEqual(app.screen.get_selected_text(), original.rstrip("\n"))
            await pilot.press("/")
            app.query_one("#search", Input).value = "line 45"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            wrapped = cast(Content, body.visual).without_spans.wrap(body.size.width)
            expected = next(i for i, line in enumerate(wrapped) if "line 45" in line.plain)
            self.assertAlmostEqual(app.query_one("#content-scroll").scroll_y, expected, delta=1)
            self.assert_line_numbers(app)
            await pilot.press("escape", "s")
            await pilot.pause()
            self.assert_line_numbers(app)
            for view in ("2", "3", "4", "1"):
                await pilot.press(view)
                await pilot.pause()
                self.assert_line_numbers(app)

    def assert_theme_colors(self, app, dark: bool) -> None:
        from textual.color import Color
        from textual.widgets import Footer, Input, OptionList

        background = Color.parse(syntax_background(dark=dark))
        foreground = Color.parse(syntax_color("plain", dark=dark))

        def role(name: str) -> Color:
            return background + Color.parse(ui_color(name, dark=dark))

        self.assertEqual(app.dark_mode, dark)
        self.assertEqual(app.theme, "github-dark" if dark else "github-light")
        self.assertEqual(app.screen.styles.background, background)
        self.assertEqual(app.screen.styles.color, foreground)
        for selector in ("#body", "#content-scroll", "#line-numbers", "#history", "#requests"):
            with self.subTest(dark=dark, selector=selector):
                widget = app.query_one(selector)
                self.assertEqual(widget.background_colors[1], background)
                self.assertEqual(widget.rich_style.bgcolor, background.rich_color)
        for selector in ("#body", "#content-scroll", "#requests", "#request-title"):
            self.assertEqual(app.query_one(selector).rich_style.color, foreground.rich_color)
        for selector in ("#line-numbers", "#connection", "#metrics"):
            self.assertEqual(app.query_one(selector).rich_style.color, role("muted").rich_color)
        with self.subTest(dark=dark, role="warning"):
            self.assertEqual(app.query_one("#notice").rich_style.color, role("warning").rich_color)
        self.assertEqual(app.query_one("#history-title").rich_style.color, role("accent").rich_color)
        for widget in (app.query_one("#masthead"), app.query_one(Footer)):
            self.assertEqual(widget.background_colors[1], role("surface"))
        for selector in ("#history", "#content-scroll"):
            widget = app.query_one(selector)
            border = role("accent" if widget.has_focus else "border")
            for edge in ("top", "right", "bottom", "left"):
                self.assertEqual(getattr(widget.styles, f"border_{edge}")[1], border)
        options = app.query_one("#requests", OptionList)
        highlighted = options.get_component_rich_style("option-list--option-highlighted")
        self.assertEqual(highlighted.bgcolor, role("selection").rich_color)
        self.assertEqual(highlighted.color, foreground.rich_color)
        search = app.query_one("#search", Input)
        self.assertEqual(search.get_component_rich_style("input--selection").bgcolor, role("selection").rich_color)
        self.assertEqual(
            app.search_style,
            f"bold {role('search_foreground').hex6} on {role('search_background').hex6}",
        )

    async def test_default_and_light_arguments_start_with_official_theme(self) -> None:
        from unittest.mock import patch

        from textual.widgets import Static

        source = 'function view() { return "世界"; }\n'
        for flags, dark in (([], True), (["--theme", "light"], False), (["--theme", "dark"], True)):
            with self.subTest(flags=flags):
                with patch.object(sys, "argv", ["local-live-render.py", *flags]):
                    args = RENDER.arguments()
                self.assertEqual(args.theme, "dark" if dark else "light")
                args.hdc = None
                store = LiveStore()
                store.feed(assembled_source("source-cloud-1", "cloud", source))
                app = LiveApp(args, store)
                async with app.run_test(size=(140, 40)) as pilot:
                    await pilot.pause()
                    self.assert_theme_colors(app, dark)
                    text = cast(Text, app.query_one("#body", Static).content)
                    self.assertEqual(text.plain, source)
                    self.assertIn(syntax_color("keyword", dark=dark), [str(span.style) for span in text.spans])
                    self.assertIn(
                        f"GITHUB {'DARK' if dark else 'LIGHT'} [t]",
                        cast(Text, app.query_one("#masthead", Static).content).plain,
                    )

    async def test_theme_toggle_preserves_text_lines_hold_scroll_and_selection(self) -> None:
        from textual.selection import SELECT_ALL
        from textual.widgets import Static

        source = '\n'.join(f'function row_{i}() {{\n\treturn "世界 é 𐐀 row {i} [bold]";\n}}' for i in range(45))
        data = (
            '======== request 1 · program rewrite · first · 10:00:00\n--- reply:\n' + source
            + '\n--- end: stop\n======== request 2 · chat · first · 10:00:01\n--- reply:\nnewer\n'
        ).encode()
        app = self.app(data)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await pilot.press("[")
            app.search_term = "return"
            app.render_detail()
            await pilot.pause()
            body = app.query_one("#body", Static)
            gutter = app.query_one("#line-numbers", Static)
            pane = app.query_one("#content-scroll")
            pane.scroll_to(y=25, animate=False)
            await pilot.pause()
            original = cast(Text, body.content).plain
            numbers = str(gutter.content)
            scroll = pane.scroll_y
            self.assertGreater(scroll, 0)
            self.assertLess(scroll, pane.max_scroll_y)
            app.screen.selections = {body: SELECT_ALL}
            selected_text = app.screen.get_selected_text()
            self.assertEqual(selected_text, original.rstrip("\n"))
            for dark in (False, True, False, True):
                await pilot.press("t")
                await pilot.pause()
                self.assert_theme_colors(app, dark)
                self.assertEqual(app.selected, 1)
                self.assertFalse(app.following)
                self.assertFalse(app.tail_output)
                self.assertEqual(pane.scroll_y, scroll)
                self.assertEqual(cast(Text, body.content).plain, original)
                self.assertEqual(str(gutter.content), numbers)
                self.assert_line_numbers(app)
                self.assertEqual(app.screen.selections, {body: SELECT_ALL})
                self.assertEqual(app.screen.get_selected_text(), selected_text)
                text = cast(Text, body.content)
                self.assertIn(syntax_color("keyword", dark=dark), [str(span.style) for span in text.spans])
                matches = [span for span in text.spans if str(span.style) == app.search_style]
                self.assertEqual(len(matches), 45)
                self.assertTrue(all(original[span.start:span.end] == "return" for span in matches))
            await pilot.press("s")
            for dark in (False, True):
                await pilot.press("t")
                await pilot.pause()
                self.assert_theme_colors(app, dark)
                self.assertFalse(app.syntax_enabled)
                text = cast(Text, body.content)
                self.assertEqual(text.plain, original)
                self.assertEqual(len(text.spans), 45)
                self.assertTrue(all(str(span.style) == app.search_style for span in text.spans))
                self.assertEqual(str(gutter.content), numbers)
                self.assertEqual(pane.scroll_y, scroll)
                self.assertEqual(app.screen.get_selected_text(), selected_text)

    async def test_history_prompts_recolor_without_label_changes(self) -> None:
        from rich.style import Style
        from textual.color import Color
        from textual.widgets import OptionList

        app = self.app(fixture().split(b"--- end: stop, 200")[0])
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            options = app.query_one("#requests", OptionList)
            labels = {str(request.sequence): cast(Text, options.get_option(str(request.sequence)).prompt).plain
                      for request in app.store.requests}
            revision = app.store.revision
            for dark in (True, False, True):
                if app.dark_mode != dark:
                    await pilot.press("t")
                    await pilot.pause()
                self.assertEqual(options.option_count, 2)
                self.assertEqual(options.highlighted, 1)
                self.assertEqual(app.selected, 2)
                self.assertTrue(app.following)
                self.assertEqual(app.store.revision, revision)
                for identity, role in (("1", "success"), ("2", "accent")):
                    prompt = cast(Text, options.get_option(identity).prompt)
                    self.assertIsInstance(prompt, Text)
                    self.assertEqual(prompt.plain, labels[identity])
                    expected = Color.parse(syntax_background(dark=dark)) + Color.parse(ui_color(role, dark=dark))
                    self.assertEqual(Style.parse(str(prompt.style)).color, expected.rich_color)

    async def test_delayed_syntax_worker_rejects_previous_theme_results(self) -> None:
        from unittest.mock import patch

        from local_live_syntax import reply_text
        from textual.widgets import Static

        source = 'function view() { return 1; }\n' + ' ' * 9000
        app = self.app(('======== request 1 · program rewrite · first · 10:00:00\n--- reply:\n' + source).encode())
        jobs: asyncio.Queue[tuple[bool, asyncio.Future[None]]] = asyncio.Queue()
        calls: list[tuple[str, str, bool]] = []

        async def delayed_render(function, clean, kind, dark):
            calls.append((clean, kind, dark))
            release = asyncio.get_running_loop().create_future()
            jobs.put_nowait((dark, release))
            await release
            return function(clean, kind, dark)

        with patch.object(RENDER.asyncio, "to_thread", side_effect=delayed_render):
            async with app.run_test(size=(100, 30)) as pilot:
                body = app.query_one("#body", Static)
                dark, release = await asyncio.wait_for(jobs.get(), 5)
                self.assertTrue(dark)
                worker = app._syntax_task
                app.search_term = "return"
                app.render_detail()
                for expected_dark in (False, True, False):
                    await pilot.press("t")
                    await pilot.pause()
                    self.assertEqual(app.dark_mode, expected_dark)
                    self.assertIs(app._syntax_task, worker)
                    release.set_result(None)
                    dark, release = await asyncio.wait_for(jobs.get(), 5)
                    self.assertEqual(dark, expected_dark)
                    text = cast(Text, body.content)
                    self.assertEqual(text.plain, source)
                    self.assertEqual(len(text.spans), 1)
                    self.assertEqual(str(text.spans[0].style), app.search_style)
                    self.assertIsNone(app._syntax_cache)
                    self.assert_line_numbers(app)
                release.set_result(None)
                await asyncio.wait_for(worker, 5)
                await pilot.pause()
                expected = reply_text(source, "program rewrite", False)
                expected.highlight_words(["return"], style=app.search_style, case_sensitive=False)
                self.assertEqual(cast(Text, body.content).spans, expected.spans)
                self.assertTrue(expected.spans)
                self.assertEqual([dark for _, _, dark in calls], [True, False, True, False])
                self.assertTrue(all(clean == source and kind == "program rewrite" for clean, kind, _ in calls))
                self.assert_theme_colors(app, False)

    async def test_jsonl_replay_renders_cloud_deltas_before_completion(self) -> None:
        from unittest.mock import patch

        from textual.widgets import Static

        chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        chunks.put_nowait(json_begin())

        async def replay(path):
            while (chunk := await chunks.get()) is not None:
                yield chunk

        app = self.app(b"")
        app.args.replay = Path("saved-live.jsonl")
        marker = '\n======== cloud 99 · plan · first · 10:00:00\n--- end: stop\n'
        with patch.object(RENDER, "replay_chunks", side_effect=replay):
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                self.assertEqual(len(app.store.requests), 1)
                self.assertEqual(app.request().status, "waiting")
                self.assertIsNone(app.request().finish)
                self.assertNotIn("Cloud snapshot", str(app.query_one("#notice", Static).content))
                reply = 'function view() { return "'
                for delta in (reply, marker, '世界"; }'):
                    chunks.put_nowait(json_event("live-cloud-1", "delta", channel="content", text=delta))
                    await pilot.pause()
                    app.tick()
                    await pilot.pause()
                    self.assertEqual(len(app.store.requests), 1)
                    self.assertEqual(app.request().status, "writing")
                    self.assertIsNone(app.request().finish)
                    self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, app.request().reply)
                    self.assertTrue(app.request().reply.endswith(delta))
                self.assertIn(marker, app.request().reply)
                chunks.put_nowait(json_event(
                    "live-cloud-1", "end", finish="stop", input_tokens=120, output_tokens=20, elapsed_ms=1234,
                ))
                chunks.put_nowait(None)
                await asyncio.wait_for(app._source_task, 5)
                app.tick()
                await pilot.pause()
                self.assertEqual(app.request().status, "done")
                self.assertEqual(app.store.connection, "Replay complete · saved log")
                self.assertNotIn("Cloud snapshot", str(app.query_one("#notice", Static).content))
                self.assert_line_numbers(app)

    async def test_reasoning_and_tools_are_separate_plain_themed_views(self) -> None:
        from textual.selection import SELECT_ALL
        from textual.widgets import Static, Tabs

        identity = "live-cloud-1"
        reply = 'function view() { return "reply only"; }'
        reasoning = '\x1b[31mfunction reason() { return "[bold] 世界"; }\x1b[0m\n\n' + '\n'.join(
            f'return reasoning {i}: ' + '世界 é 𐐀 long line ' * 8 for i in range(35)
        )
        tools = '{"name":"function tool","arguments":"return [bold] 世界"}\n\n' + reasoning
        app = self.app(
            json_begin()
            + json_event(identity, "delta", channel="content", text=reply)
            + json_event(identity, "delta", channel="reasoning", text=reasoning)
            + json_event(identity, "delta", channel="tool", text=tools)
        )
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            self.assertEqual(app.view, "reply")
            body = app.query_one("#body", Static)
            self.assertEqual(cast(Text, body.content).plain, reply)
            self.assertTrue(cast(Text, body.content).spans)
            for key, view, source in (("5", "reasoning", reasoning), ("6", "tools", tools)):
                await pilot.press(key)
                await pilot.pause()
                self.assertEqual(app.view, view)
                self.assertEqual(app.query_one("#tabs", Tabs).active, view)
                expected = sanitize(source).expandtabs(4)
                self.assertEqual(cast(Text, body.content).plain, expected)
                self.assertFalse(cast(Text, body.content).spans)
                app.hold_output()
                pane = app.query_one("#content-scroll")
                pane.scroll_to(y=10, animate=False)
                await pilot.pause()
                scroll = pane.scroll_y
                app.screen.selections = {body: SELECT_ALL}
                for dark in (False, True):
                    await pilot.press("t")
                    await pilot.pause()
                    self.assert_theme_colors(app, dark)
                    self.assertEqual(pane.scroll_y, scroll)
                    self.assertFalse(app.following)
                    self.assertFalse(cast(Text, body.content).spans)
                    self.assertEqual(app.screen.get_selected_text(), expected.rstrip("\n"))
                    self.assert_line_numbers(app)
                for width, height in ((40, 20), (24, 12), (140, 40)):
                    await pilot.resize_terminal(width, height)
                    await pilot.pause()
                    self.assertEqual(cast(Text, body.content).plain, expected)
                    self.assertFalse(cast(Text, body.content).spans)
                    self.assert_line_numbers(app)
                    self.assertLessEqual(pane.region.right, width)
                channel = "reasoning" if view == "reasoning" else "tool"
                pane.scroll_home(animate=False)
                app.store.feed(json_event(identity, "delta", channel=channel, text="\nextra activity"))
                app.tick()
                await pilot.pause()
                self.assertEqual(pane.scroll_y, 0)
                self.assertTrue(cast(Text, body.content).plain.endswith("extra activity"))
                self.assertEqual(app.request().reply, reply)
                await pilot.press("f")
                await pilot.pause()
                self.assertAlmostEqual(pane.scroll_y, pane.max_scroll_y, delta=1)
            for key, view in (("2", "prompt"), ("3", "problem"), ("4", "metrics"), ("1", "reply")):
                await pilot.press(key)
                await pilot.pause()
                self.assertEqual(app.view, view)
                self.assert_line_numbers(app)
            self.assertEqual(cast(Text, body.content).plain, reply)
            self.assertTrue(cast(Text, body.content).spans)

    async def test_mode_connection_switch_preserves_held_request(self) -> None:
        from unittest.mock import patch

        from textual.widgets import Static

        modes: asyncio.Queue[str] = asyncio.Queue()

        async def source(instance, store):
            while True:
                mode = await modes.get()
                store.restart()
                store.set_connection(f"Connected; following live requests; mode={mode}, log={mode}-live.jsonl")
                store.feed(json_begin(f"live-{mode}-1", "cloud" if mode == "deepseek" else mode))
                store.feed(json_event(f"live-{mode}-1", "delta", channel="content", text="function view() {}\n" * 60))

        app = self.app(b"")
        app.args.hdc = "unused-hdc"
        with patch.object(RENDER.PhoneSource, "run", new=source):
            async with app.run_test(size=(100, 30)) as pilot:
                modes.put_nowait("deepseek")
                await pilot.pause()
                app.tick()
                await pilot.pause()
                app.hold_output()
                pane = app.query_one("#content-scroll")
                pane.scroll_to(y=10, animate=False)
                await pilot.pause()
                selected = app.selected
                scroll = pane.scroll_y
                original = cast(Text, app.query_one("#body", Static).content).plain
                for mode in ("local", "server"):
                    modes.put_nowait(mode)
                    await pilot.pause()
                    app.tick()
                    await pilot.pause()
                    self.assertIn(f"mode={mode}", str(app.query_one("#connection", Static).content))
                    self.assertEqual(app.selected, selected)
                    self.assertFalse(app.following)
                    self.assertFalse(app.tail_output)
                    self.assertEqual(pane.scroll_y, scroll)
                    self.assertEqual(cast(Text, app.query_one("#body", Static).content).plain, original)
                await pilot.press("f")
                await pilot.pause()
                self.assertEqual(app.request().source, "server")
                self.assertEqual(len(app.store.requests), 3)

    async def test_provider_metrics_and_completion_status_override(self) -> None:
        from textual.widgets import OptionList, Static

        app = self.app(b"")
        async with app.run_test(size=(100, 30)) as pilot:
            for source, status in (("cloud", "error"), ("server", "cancelled")):
                identity = f"live-{source}-1"
                app.store.feed(
                    json_begin(identity, source)
                    + json_event(identity, "end", finish="stop", status=status, elapsed_ms=1234, output_tokens=20)
                )
                app.tick()
                await pilot.pause()
                self.assertEqual(app.request().status, status)
                self.assertEqual(app.request().finish, "stop")
                title = cast(Text, app.query_one("#request-title", Static).content).plain
                self.assertIn(status.upper(), title)
                options = app.query_one("#requests", OptionList)
                self.assertIn(status.upper(), cast(Text, options.get_option(str(app.selected)).prompt).plain)
                await pilot.press("4")
                await pilot.pause()
                metrics = cast(Text, app.query_one("#body", Static).content).plain
                self.assertIn(f"Status: {status}", metrics)
                self.assertIn("Provider request time: 1.23 s", metrics)
                self.assertNotIn("Native decode speed:", metrics)
                self.assertNotIn("Native prefill:", metrics)
                self.assertNotIn("tok/s", metrics)
                footer = str(app.query_one("#metrics", Static).content)
                self.assertIn("PROVIDER REQUEST TIME 1.23 s", footer)
                self.assertNotIn("PREFILL", footer)
                self.assertNotIn("DECODE", footer)
                self.assertNotIn("tok/s", footer)
                self.assertIsNone(app.request().tokens_per_second)

    async def test_legacy_snapshot_notice_and_current_help_text(self) -> None:
        import contextlib
        import io
        from unittest.mock import patch

        from textual.widgets import Static

        app = self.app(fixture())
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await pilot.press("[")
            await pilot.pause()
            self.assertIn("Cloud snapshot", str(app.query_one("#notice", Static).content))
            await pilot.press("2")
            await pilot.pause()
            notice = str(app.query_one("#notice", Static).content)
            self.assertIn("phone's selected generation mode", notice)
            self.assertNotIn("latest local", notice)
            with patch.object(app, "notify") as notify:
                app.action_help()
                self.assertIn("5: Reasoning", notify.call_args.args[0])
                self.assertIn("6: Tools", notify.call_args.args[0])
        with patch.object(sys, "argv", ["local-live-render.py", "--help"]):
            output = io.StringIO()
            with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as stopped:
                RENDER.arguments()
            self.assertEqual(stopped.exception.code, 0)
            help_text = " ".join(output.getvalue().split())
            self.assertIn("cloud, local or server", help_text)
            self.assertIn("phone's selected generation mode", help_text)
            self.assertNotIn("without changing the app", help_text)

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
