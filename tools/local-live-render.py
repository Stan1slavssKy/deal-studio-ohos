#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, cast

from local_live import LiveStore, Request, sanitize
from local_live_source import PhoneSource

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="VERA LIVE — watch model requests from the phone, without changing the app.",
        epilog="TUI setup: python3 -m venv .local-live-venv && "
        ".local-live-venv/bin/python -m pip install -r tools/local-live-requirements.txt",
    )
    parser.add_argument("--all", action="store_true", help="read the log from the beginning")
    parser.add_argument("--prompt", action="store_true", help="print the last local request's full prompt")
    parser.add_argument("--plain", action="store_true", help="print raw log bytes (including any terminal control sequences)")
    parser.add_argument("--replay", type=Path, help="read a saved live log instead of the phone")
    parser.add_argument("--hdc", default="hdc", help=argparse.SUPPRESS)
    parser.add_argument("--color", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.replay and args.prompt:
        parser.error("--prompt reads the phone's last full prompt; it cannot be used with --replay")
    return args


async def replay_chunks(path: Path) -> AsyncIterator[bytes]:
    with path.open("rb") as stream:
        while chunk := stream.read(65536):
            yield chunk
            await asyncio.sleep(0)


async def plain(args: argparse.Namespace) -> None:
    def output(data: bytes) -> None:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    if args.replay:
        async for chunk in replay_chunks(args.replay):
            output(chunk)
    else:
        source = PhoneSource(args.hdc, os.environ.get("VERA_PHONE"), args.all)
        if args.prompt:
            data = await source.read_prompt()
            output(sanitize(data.decode("utf-8", errors="replace")).encode() if sys.stdout.isatty() else data)
        else:
            await source.run(LiveStore(), output)


def number(value: int | None) -> str:
    return f"{value:,}" if value is not None else "—"


def duration(value: float | None) -> str:
    return f"{value / 1000:.2f} s" if value is not None else "—"


def main() -> None:
    args = arguments()
    if args.plain or args.prompt or not sys.stdout.isatty():
        asyncio.run(plain(args))
        return
    try:
        app_type = make_app()
    except ModuleNotFoundError as error:
        if error.name not in ("textual", "rich"):
            raise
        raise RuntimeError(
            "Textual is not installed. Run:\n"
            "  python3 -m venv .local-live-venv\n"
            "  .local-live-venv/bin/python -m pip install -r tools/local-live-requirements.txt\n"
            "Or use ./local-live.sh --plain."
        ) from None
    app_type(args).run()


def make_app():
    from rich.text import Text
    from textual import events
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.scrollbar import ScrollTo, ScrollUp
    from textual.widgets import Footer, Input, OptionList, Static, Tab, Tabs
    from textual.widgets.option_list import Option

    colors = {
        "waiting": "#e5be73", "writing": "#64d8cf", "done": "#8ed49f",
        "limit": "#e5be73", "cancelled": "#a6b0c3", "error": "#f38ba8",
        "interrupted": "#e5be73", "unknown": "#a6b0c3", "blocked": "#e5be73",
    }

    class ContentScroll(VerticalScroll):
        def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
            cast(LiveApp, self.app).hold_output()

        def on_key(self, event: events.Key) -> None:
            if event.key in ("up", "pageup", "home", "ctrl+home"):
                cast(LiveApp, self.app).hold_output()

        def on_scroll_to(self, message: ScrollTo) -> None:
            if message.y is not None and message.y < self.max_scroll_y:
                cast(LiveApp, self.app).hold_output()

        def on_scroll_up(self, message: ScrollUp) -> None:
            cast(LiveApp, self.app).hold_output()

    class LiveApp(App):
        TITLE = "VERA LIVE"
        ENABLE_COMMAND_PALETTE = False
        CSS = """
        Screen { background: #10151e; color: #dce4ef; }
        #masthead { height: auto; min-height: 1; padding: 0 1; background: #1b2533; }
        #connection { height: auto; max-height: 3; padding: 0 1; color: #98a8be; }
        #workspace { height: 1fr; }
        #history { width: 29; border: round #354258; margin: 0 0 0 1; }
        #history-title { height: auto; padding: 0 1; color: #64d8cf; }
        #requests { height: 1fr; border: none; background: #10151e; padding: 0; }
        OptionList > .option-list--option-highlighted { background: #263950; color: #ffffff; }
        OptionList > .option-list--option { padding: 0 1; }
        #detail { width: 1fr; min-width: 0; padding: 0 1; }
        #request-title { height: auto; max-height: 4; padding: 0 1; }
        #tabs { height: 3; }
        #notice { height: auto; max-height: 4; padding: 0 1; color: #e5be73; }
        #search { display: none; height: 3; }
        #search.visible { display: block; }
        #content-scroll { height: 1fr; border: round #354258; padding: 0 1; overflow-x: hidden; }
        #content-scroll:focus { border: round #64d8cf; }
        #body { height: auto; width: 1fr; min-width: 0; }
        #metrics { height: auto; max-height: 5; padding: 0 1; color: #98a8be; }
        Footer { background: #1b2533; }
        Screen.narrow #history { display: none; }
        Screen.narrow.history-open #history { display: block; width: 100%; margin: 0; }
        Screen.narrow.history-open #detail { display: none; }
        Screen.tiny #connection, Screen.tiny #metrics { display: none; }
        """
        BINDINGS = [
            Binding("q", "quit", "Quit"),
            Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
            Binding("f", "follow", "Follow"),
            Binding("h", "history", "History"),
            Binding("[", "previous", "Previous", show=False),
            Binding("]", "next", "Next", show=False),
            Binding("1", "view('reply')", "Reply", show=False),
            Binding("2", "view('prompt')", "Prompt", show=False),
            Binding("3", "view('problem')", "Errors", show=False),
            Binding("4", "view('metrics')", "Metrics", show=False),
            Binding("/", "search", "Search"),
            Binding("escape", "dismiss", "Back", show=False),
            Binding("?", "help", "Help"),
        ]

        def __init__(self, args: argparse.Namespace, store: LiveStore | None = None) -> None:
            super().__init__()
            self.args = args
            self.store = store if store is not None else LiveStore()
            self.selected: int | None = None
            self.following = True
            self.tail_output = True
            self.view = "reply"
            self.search_term = ""
            self._revision = -1
            self._options: dict[int, str] = {}
            self._body_key: tuple | None = None
            self._selection_changed = False
            self._source_task: asyncio.Task | None = None

        def compose(self) -> ComposeResult:
            yield Static("", id="masthead", markup=False)
            yield Static("Waiting for source", id="connection", markup=False)
            with Horizontal(id="workspace"):
                with Vertical(id="history"):
                    yield Static("REQUESTS", id="history-title", markup=False)
                    yield OptionList(id="requests")
                with Vertical(id="detail"):
                    yield Static("Waiting for a model request", id="request-title", markup=False)
                    yield Tabs(Tab("Reply", id="reply"), Tab("Prompt", id="prompt"),
                               Tab("Errors", id="problem"), Tab("Metrics", id="metrics-tab"), id="tabs")
                    yield Static("", id="notice", markup=False)
                    yield Input(placeholder="Find in this view · Enter: next · Esc: close", id="search")
                    with ContentScroll(id="content-scroll", can_focus=True):
                        yield Static("", id="body", markup=False)
                    yield Static("", id="metrics", markup=False)
            yield Footer()

        def on_mount(self) -> None:
            self.on_resize()
            self.refresh_view()
            self.set_interval(0.1, self.tick)
            self.query_one("#content-scroll").focus()
            self._source_task = asyncio.create_task(self.read_source())

        async def read_source(self) -> None:
            try:
                if self.args.replay:
                    self.store.set_connection("Replay · saved log")
                    async for chunk in replay_chunks(self.args.replay):
                        self.store.feed(chunk)
                    self.store.end_stream()
                    self.store.set_connection("Replay complete · saved log")
                elif self.args.hdc:
                    await PhoneSource(self.args.hdc, os.environ.get("VERA_PHONE"), self.args.all).run(self.store)
            except (OSError, RuntimeError) as error:
                self.store.end_stream()
                self.store.set_connection(f"Source error · {sanitize(str(error))}")

        async def on_unmount(self) -> None:
            if self._source_task is not None:
                self._source_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._source_task

        def on_resize(self, event: events.Resize | None = None) -> None:
            size = event.size if event is not None else self.size
            self.screen.set_class(size.width < 90, "narrow")
            self.screen.set_class(size.height < 18, "tiny")
            if self.is_running and self.tail_output and self.view == "reply":
                self.call_later(self.anchor_output)

        def anchor_output(self) -> None:
            if self.tail_output and self.view == "reply":
                for pane in self.query("#content-scroll"):
                    pane.scroll_end(animate=False, x_axis=False, immediate=True)

        def request(self) -> Request | None:
            return next((r for r in self.store.requests if r.sequence == self.selected), None)

        def tick(self) -> None:
            if not self.query("#metrics"):
                return
            if self.store.revision != self._revision:
                self.refresh_view()
            self.refresh_metrics()
            self.anchor_output()

        def refresh_view(self) -> None:
            self._revision = self.store.revision
            requests = self.store.requests
            if requests and (self.following or self.request() is None):
                sequence = requests[-1].sequence
                if sequence != self.selected:
                    self.selected = sequence
                    self._selection_changed = True
            self.query_one("#connection", Static).update(self.store.connection)
            self.query_one("#masthead", Static).update(Text.assemble(
                ("VERA LIVE", "bold #64d8cf"), "   MODEL OBSERVATORY   ·   ",
                ("FOLLOW" if self.following and self.tail_output else "HOLD", "bold #e5be73"),
                f"   ·   {len(requests)} requests",
            ))
            options = self.query_one("#requests", OptionList)
            keys = {r.sequence for r in requests}
            with options.prevent(OptionList.OptionHighlighted):
                for sequence in list(self._options):
                    if sequence not in keys:
                        options.remove_option(str(sequence))
                        del self._options[sequence]
                for request in requests:
                    label = f"{request.request_id} · {request.kind}\n{request.source.upper()} · {request.status.upper()} · {request.turn}"
                    if self._options.get(request.sequence) != label:
                        text = Text(label, style=colors.get(request.status, "#dce4ef"), overflow="fold")
                        if request.sequence in self._options:
                            options.replace_option_prompt(str(request.sequence), text)
                        else:
                            options.add_option(Option(text, id=str(request.sequence)))
                        self._options[request.sequence] = label
                if self.selected in keys:
                    options.highlighted = next(i for i, r in enumerate(requests) if r.sequence == self.selected)
            self.render_detail()

        def render_detail(self) -> None:
            request = self.request()
            if request is None:
                self.query_one("#body", Static).update(Text(
                    "Ready when the model is.\n\nStart generation on the phone. Requests, prompts, repairs and replies "
                    "will appear here.\n\nLocal and recorded cloud requests share this view.\n"
                    "No app rebuild or model restart is needed.", style="#98a8be", overflow="fold"))
                return
            title = Text(overflow="fold")
            title.append(f"{request.request_id.upper()}  ·  {request.kind}  ·  {request.turn.upper()}\n", style="bold")
            title.append(f"{request.source.upper()}  ·  {request.model or ('on-device model' if request.source == 'local' else 'model not recorded')}  ·  "
                         f"{request.time_label}  ·  {request.status.upper()}", style=colors.get(request.status))
            self.query_one("#request-title", Static).update(title)
            notices = []
            if request.problem and self.view != "problem":
                problem = sanitize(request.problem).strip().splitlines()
                notices.append("REPAIR · " + (problem[0][:160] if problem else "See Errors"))
            if not self.following or not self.tail_output:
                newer = sum(r.sequence > request.sequence for r in self.store.requests)
                notices.append(f"HOLD · {newer} newer requests · f resumes live following")
            if self.view == "prompt":
                notices.append("Log excerpt, not the full prompt · --prompt prints the latest local full prompt")
            if request.source == "cloud":
                notices.append("Cloud snapshot · recorded after completion, not a live token stream")
            self.query_one("#notice", Static).update("\n".join(notices))
            raw = {
                "reply": request.reply or "Waiting for output…",
                "prompt": request.prompt or "No prompt excerpt recorded.",
                "problem": request.problem or "No compiler errors or repair checks recorded.",
                "metrics": self.metric_details(request),
            }[self.view]
            key = (request.sequence, self.view, raw, self.search_term)
            if key != self._body_key:
                self._body_key = key
                text = Text(sanitize(raw).expandtabs(4), overflow="fold", no_wrap=False)
                if self.view == "problem" and request.problem:
                    text.stylize("#f38ba8")
                if self.search_term:
                    text.highlight_words([self.search_term], style="bold black on #e5be73", case_sensitive=False)
                self.query_one("#body", Static).update(text)
                pane = self.query_one("#content-scroll", ContentScroll)
                pane.border_title = {"reply": "OUTPUT", "prompt": "PROMPT EXCERPT", "problem": "REPAIR DIAGNOSTICS", "metrics": "MEASUREMENTS"}[self.view]
                if self._selection_changed:
                    pane.scroll_home(animate=False)
                    self._selection_changed = False
                if self.view == "reply" and self.tail_output:
                    self.call_after_refresh(pane.scroll_end, animate=False, x_axis=False)
            self.refresh_metrics()

        def metric_details(self, request: Request) -> str:
            cache_label = "Reused prefix" if request.cache_kind == "kept" else "Provider cached input"
            rows = [
                ("Source", request.source), ("Model", request.model or "Not recorded"),
                ("Finish", request.finish or "In progress"),
                ("Input tokens", number(request.input_tokens)),
                (cache_label, number(request.cached_tokens)),
                ("Output tokens", number(request.output_tokens)),
                ("Output budget", number(request.token_limit)),
                ("Prompt characters", number(request.prompt_chars)),
                ("Native prefill", duration(request.prefill_ms)),
                ("Native decode", duration(request.decode_ms)),
                ("Native total" if request.source == "local" else "Provider request time", duration(request.elapsed_ms)),
                ("Native decode speed", f"{request.tokens_per_second:.1f} tok/s" if request.tokens_per_second is not None else "—"),
            ]
            return "\n".join(f"{name}: {value}" for name, value in rows) + (
                "\n\n— means not reported. Log arrival time is not model latency.\n"
                "Native timings exclude queue/model loading; local kept tokens are not provider cache hits.\n"
                "No estimated token counts or completion percentages.\n\nRecorded summary:\n" + (request.summary or "Not finished yet.")
            )

        def refresh_metrics(self) -> None:
            request = self.request()
            if request is None:
                return
            if request.finish is None:
                elapsed = time.monotonic() - request.observed_at
                phase = "Receiving output" if request.first_output_at is not None else "Waiting for output"
                value = f"{phase} · observed {elapsed:.1f} s · tokens and timings reported on completion"
            else:
                rate = f" · {request.tokens_per_second:.1f} tok/s" if request.tokens_per_second is not None else ""
                value = (f"IN {number(request.input_tokens)} · {request.cache_kind or 'CACHE'} {number(request.cached_tokens)}"
                         f" · OUT {number(request.output_tokens)}\n"
                         f"PREFILL {duration(request.prefill_ms)} · DECODE {duration(request.decode_ms)}"
                         f" · TOTAL {duration(request.elapsed_ms)}{rate}")
            self.query_one("#metrics", Static).update(value)

        def hold_output(self) -> None:
            if self.tail_output or self.following:
                self.tail_output = self.following = False
                self.refresh_view()

        def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
            if self.query_one("#requests").has_focus:
                self.select_option(event.option_id)

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            self.select_option(event.option_id)
            self.screen.remove_class("history-open")
            self.query_one("#content-scroll").focus()

        def select_option(self, identity: str | None) -> None:
            if identity is None or self.selected == int(identity):
                return
            self.selected = int(identity)
            self.following = False
            self.tail_output = False
            self._selection_changed = True
            self.refresh_view()

        def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
            view = "metrics" if event.tab.id == "metrics-tab" else event.tab.id
            if view is not None:
                self.view = view
                self._selection_changed = True
                self.render_detail()

        def action_follow(self) -> None:
            self.following = self.tail_output = True
            self.screen.remove_class("history-open")
            self.refresh_view()
            if self.view == "reply":
                self.call_after_refresh(self.query_one("#content-scroll").scroll_end, animate=False, x_axis=False)

        def action_history(self) -> None:
            if self.screen.has_class("narrow"):
                self.screen.toggle_class("history-open")
            self.query_one("#requests").focus()

        def navigate(self, delta: int) -> None:
            if not self.store.requests:
                return
            index = next((i for i, r in enumerate(self.store.requests) if r.sequence == self.selected), 0)
            index = max(0, min(len(self.store.requests) - 1, index + delta))
            self.select_option(str(self.store.requests[index].sequence))

        def action_previous(self) -> None:
            self.navigate(-1)

        def action_next(self) -> None:
            self.navigate(1)

        def action_view(self, view: str) -> None:
            self.query_one("#tabs", Tabs).active = "metrics-tab" if view == "metrics" else view

        def action_search(self) -> None:
            search = self.query_one("#search", Input)
            search.add_class("visible")
            search.focus()

        def on_input_changed(self, event: Input.Changed) -> None:
            self.search_term = event.value
            self.render_detail()

        def on_input_submitted(self, event: Input.Submitted) -> None:
            if not event.value or self._body_key is None:
                return
            raw = sanitize(self._body_key[2]).expandtabs(4)
            pane = self.query_one("#content-scroll", ContentScroll)
            wrapped = Text(raw, overflow="fold").wrap(self.console, max(1, self.query_one("#body").size.width))
            matches = [i for i, line in enumerate(wrapped) if event.value.casefold() in line.plain.casefold()]
            if matches:
                self.hold_output()
                target = next((i for i in matches if i > pane.scroll_y + 1), matches[0])
                pane.scroll_to(y=target, animate=False)

        def action_dismiss(self) -> None:
            self.query_one("#search", Input).remove_class("visible")
            self.screen.remove_class("history-open")
            self.query_one("#content-scroll").focus()

        def action_help(self) -> None:
            self.notify("Tab: switch focus · 1–4: views · [ / ]: requests · h: history · f: follow\n"
                        "Scroll up: hold output · /: find · q: quit monitor, not the model\n"
                        "Select text with the mouse; use your terminal's copy shortcut.", title="VERA LIVE", timeout=10)

    return LiveApp


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    except (OSError, RuntimeError, ValueError) as error:
        print(sanitize(str(error)), file=sys.stderr)
        sys.exit(1)
