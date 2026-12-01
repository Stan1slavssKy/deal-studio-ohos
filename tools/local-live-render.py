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
        description="VERA LIVE — follow the phone's selected cloud, local or server generation mode automatically.",
        epilog="TUI setup: python3 -m venv .local-live-venv && "
        ".local-live-venv/bin/python -m pip install -r tools/local-live-requirements.txt",
    )
    parser.add_argument("--all", action="store_true", help="read the log from the beginning")
    parser.add_argument("--prompt", action="store_true", help="print the last full prompt for the phone's selected generation mode")
    parser.add_argument("--plain", action="store_true", help="print raw log bytes (including any terminal control sequences)")
    parser.add_argument("--replay", type=Path, help="read a saved live log instead of the phone")
    parser.add_argument("--hdc", default="hdc", help=argparse.SUPPRESS)
    parser.add_argument("--color", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--theme", choices=("light", "dark"), default="dark", help="GitHub theme (default: dark; t switches in the monitor)")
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
    from local_live_syntax import cached_reply_text, reply_text
    from rich.text import Text
    from textual import events
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.color import Color
    from textual.content import Content
    from textual.theme import Theme
    from textual.scrollbar import ScrollTo, ScrollUp
    from textual.widgets import Footer, Input, OptionList, Static, Tab, Tabs
    from textual.widgets.option_list import Option
    from vera_syntax import syntax_background, syntax_color, ui_color

    status_roles = {
        "waiting": "warning", "writing": "accent", "done": "success",
        "limit": "warning", "cancelled": "muted", "error": "error",
        "interrupted": "warning", "unknown": "muted", "blocked": "warning",
    }

    def theme_color(role: str, dark: bool) -> str:
        background = Color.parse(syntax_background(dark=dark))
        return (background + Color.parse(ui_color(role, dark=dark))).hex6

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

    class LineNumbers(Static):
        ALLOW_SELECT = False

    class LiveApp(App):
        TITLE = "VERA LIVE"
        ENABLE_COMMAND_PALETTE = False
        CSS = """
        Screen { background: $background; color: $foreground; }
        #masthead { height: auto; min-height: 1; padding: 0 1; background: $surface; }
        #connection { height: auto; max-height: 3; padding: 0 1; color: $foreground-muted; }
        #workspace { height: 1fr; }
        #history { width: 29; border: round $border; margin: 0 0 0 1; }
        #history-title { height: auto; padding: 0 1; color: $accent; }
        #requests { height: 1fr; border: none; background: $background; padding: 0; }
        OptionList > .option-list--option-highlighted { background: $selection; color: $foreground; }
        OptionList > .option-list--option { padding: 0 1; }
        #detail { width: 1fr; min-width: 0; padding: 0 1; }
        #request-title { height: auto; max-height: 4; padding: 0 1; }
        #tabs { height: 3; }
        #notice { height: auto; max-height: 4; padding: 0 1; color: $warning; }
        #search { display: none; height: 3; }
        #search.visible { display: block; }
        #content-scroll { height: 1fr; border: round $border; padding: 0 1; overflow-x: hidden; }
        #content-scroll:focus { border: round $accent; }
        #source-row { height: auto; width: 1fr; min-width: 0; }
        #line-numbers { height: auto; width: 3; padding: 0 1 0 0; color: $foreground-muted; text-align: right; text-wrap: nowrap; text-overflow: clip; }
        #body { height: auto; width: 1fr; min-width: 0; text-wrap: wrap; text-overflow: fold; }
        #metrics { height: auto; max-height: 5; padding: 0 1; color: $foreground-muted; }
        Footer { background: $surface; }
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
            Binding("5", "view('reasoning')", "Reasoning", show=False),
            Binding("6", "view('tools')", "Tools", show=False),
            Binding("7", "view('code')", "Code", show=False),
            Binding("/", "search", "Search"),
            Binding("s", "syntax", "Syntax"),
            Binding("t", "theme", "Theme"),
            Binding("escape", "dismiss", "Back", show=False),
            Binding("?", "help", "Help"),
        ]

        def __init__(self, args: argparse.Namespace, store: LiveStore | None = None) -> None:
            super().__init__()
            self.args = args
            for dark in (False, True):
                palette = {role: theme_color(role, dark) for role in (
                    "surface", "border", "accent", "focus", "muted", "warning", "error", "success", "selection"
                )}
                self.register_theme(Theme(
                    name="github-dark" if dark else "github-light", dark=dark,
                    primary=palette["accent"], secondary=palette["accent"], accent=palette["accent"],
                    foreground=syntax_color("plain", dark=dark), background=syntax_background(dark=dark),
                    surface=palette["surface"], panel=palette["surface"], warning=palette["warning"],
                    error=palette["error"], success=palette["success"], text_alpha=1.0,
                    variables={
                        "warning": palette["warning"], "error": palette["error"], "success": palette["success"],
                        "foreground-muted": palette["muted"], "border": palette["border"],
                        "border-blurred": palette["border"], "selection": palette["selection"],
                        "footer-background": palette["surface"], "footer-key-foreground": palette["accent"],
                        "input-selection-background": palette["selection"],
                        "block-cursor-background": palette["focus"],
                        "block-cursor-foreground": syntax_background(dark=dark),
                    },
                ))
            self.dark_mode = getattr(args, "theme", "dark") != "light"
            self.theme = "github-dark" if self.dark_mode else "github-light"
            self.store = store if store is not None else LiveStore()
            self.selected: int | None = None
            self.following = True
            self.tail_output = True
            self.view = "code"
            self.search_term = ""
            self.syntax_enabled = True
            self._syntax_task: asyncio.Task | None = None
            self._syntax_pending: tuple | None = None
            self._syntax_context: tuple | None = None
            self._syntax_generation = 0
            self._syntax_latest = ""
            self._syntax_cache: Text | None = None
            self._revision = -1
            self._options: dict[int, str] = {}
            self._body_key: tuple | None = None
            self._selection_changed = False
            self._source_task: asyncio.Task | None = None
            self._line_number_key: tuple[str, int] | None = None

        def compose(self) -> ComposeResult:
            yield Static("", id="masthead", markup=False)
            yield Static("Waiting for source", id="connection", markup=False)
            with Horizontal(id="workspace"):
                with Vertical(id="history"):
                    yield Static("REQUESTS", id="history-title", markup=False)
                    yield OptionList(id="requests")
                with Vertical(id="detail"):
                    yield Static("Waiting for a model request", id="request-title", markup=False)
                    yield Tabs(Tab("Code", id="code"), Tab("Reply", id="reply"), Tab("Prompt", id="prompt"),
                               Tab("Errors", id="problem"), Tab("Metrics", id="metrics-tab"),
                               Tab("Reasoning", id="reasoning"), Tab("Tools", id="tools"),
                               active="metrics-tab" if self.view == "metrics" else self.view, id="tabs")
                    yield Static("", id="notice", markup=False)
                    yield Input(placeholder="Find in this view · Enter: next · Esc: close", id="search")
                    with ContentScroll(id="content-scroll", can_focus=True):
                        with Horizontal(id="source-row"):
                            yield LineNumbers("", id="line-numbers", markup=False)
                            yield Static("", id="body", markup=False)
                    yield Static("", id="metrics", markup=False)
            yield Footer()

        def on_mount(self) -> None:
            self.on_resize()
            self.refresh_view()
            self.screen.screen_layout_refresh_signal.subscribe(self, self.after_layout, immediate=True)
            self.call_after_refresh(self.sync_line_numbers)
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
            self._syntax_pending = None
            if self._syntax_task is not None:
                self._syntax_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._syntax_task
            if self._source_task is not None:
                self._source_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._source_task

        def on_resize(self, event: events.Resize | None = None) -> None:
            size = event.size if event is not None else self.size
            self.screen.set_class(size.width < 90, "narrow")
            self.screen.set_class(size.height < 18, "tiny")
            if self.is_running and self.tail_output and self.view in ("code", "reply", "reasoning", "tools"):
                self.call_after_refresh(self.anchor_output)

        def after_layout(self, screen: object) -> None:
            self.sync_line_numbers()
            self.anchor_output()

        def sync_line_numbers(self) -> None:
            body = self.query_one("#body", Static)
            gutter = self.query_one("#line-numbers", LineNumbers)
            content = cast(Content, body.visual).without_spans
            width = max(3, len(str(content.plain.count("\n") + 1)) + 1)
            if gutter.styles.width is None or gutter.styles.width.value != width:
                gutter.styles.width = width
                return
            if body.size.width <= 0 or not body.visible:
                return
            key = (content.plain, body.size.width)
            if key == self._line_number_key:
                return
            self._line_number_key = key
            rows = []
            for number, line in enumerate(content.split(allow_blank=True), 1):
                rows.append(str(number))
                rows.extend("" for _ in range(len(line.wrap(body.size.width)) - 1))
            gutter.styles.height = len(rows)
            gutter.update("\n".join(rows))

        def anchor_output(self) -> None:
            if self.tail_output and self.view in ("code", "reply", "reasoning", "tools"):
                for pane in self.query("#content-scroll"):
                    pane.scroll_end(animate=False, x_axis=False, immediate=True)

        def request(self) -> Request | None:
            return next((r for r in self.store.requests if r.sequence == self.selected), None)

        def code_artifact(self, request: Request) -> Request | None:
            return next((r for r in reversed(self.store.requests)
                         if r.kind == "assembled source" and r.source == request.source
                         and r.sequence <= request.sequence), None)

        def code_content(self, request: Request | None) -> str:
            artifact = self.code_artifact(request) if request is not None else None
            if artifact is None:
                return ("No assembled source recorded yet. Generate or refine a program on an updated phone "
                        "to see the final source here.\n\nReply shows model output separately; "
                        "JSON and patches are not the assembled program.")
            return artifact.reply or "Receiving assembled source…"

        def tick(self) -> None:
            if not self.query("#metrics"):
                return
            if self.store.revision != self._revision:
                self.refresh_view()
            self.refresh_metrics()
            self.anchor_output()

        def color(self, role: str) -> str:
            return theme_color(role, self.dark_mode)

        def status_color(self, status: str) -> str:
            return self.color(status_roles.get(status, "muted"))

        @property
        def search_style(self) -> str:
            return f"bold {self.color('search_foreground')} on {self.color('search_background')}"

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
                ("VERA LIVE", f"bold {self.color('accent')}"), "   MODEL OBSERVATORY   ·   ",
                ("FOLLOW" if self.following and self.tail_output else "HOLD", f"bold {self.color('warning')}"),
                f"   ·   {len(requests)} requests   ·   SYNTAX {'ON' if self.syntax_enabled else 'OFF'} [s]",
                f"   ·   GITHUB {'DARK' if self.dark_mode else 'LIGHT'} [t]",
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
                    option_key = f"{self.theme}:{label}"
                    if self._options.get(request.sequence) != option_key:
                        text = Text(label, style=self.status_color(request.status), overflow="fold")
                        if request.sequence in self._options:
                            options.replace_option_prompt(str(request.sequence), text)
                        else:
                            options.add_option(Option(text, id=str(request.sequence)))
                        self._options[request.sequence] = option_key
                if self.selected in keys:
                    options.highlighted = next(i for i, r in enumerate(requests) if r.sequence == self.selected)
            self.render_detail()

        def render_detail(self) -> None:
            request = self.request()
            if request is None:
                self._syntax_generation += 1
                self._syntax_context = None
                self._syntax_cache = None
                self._syntax_pending = None
                self._syntax_latest = ""
                self.query_one("#body", Static).update(Text(
                    self.code_content(None) if self.view == "code" else
                    "Ready when the model is.\n\nStart generation on the phone. Requests, prompts, repairs and replies "
                    "will appear here.\n\nCloud, local and server requests share this view.\n"
                    "The phone's selected generation mode is followed automatically.\n"
                    "Automatic selection needs an app that writes generation-mode.json; older apps use the legacy log.",
                    style=self.color("muted"), overflow="fold"))
                return
            title = Text(overflow="fold")
            title.append(f"{request.request_id.upper()}  ·  {request.kind}  ·  {request.turn.upper()}\n", style="bold")
            model_label = ("final source marker" if request.kind == "assembled source" else
                           request.model or ('on-device model' if request.source == 'local' else 'model not recorded'))
            title.append(f"{request.source.upper()}  ·  {model_label}  ·  "
                         f"{request.time_label}  ·  {request.status.upper()}", style=self.status_color(request.status))
            self.query_one("#request-title", Static).update(title)
            notices = []
            if request.problem and self.view != "problem":
                problem = sanitize(request.problem).strip().splitlines()
                notices.append("REPAIR · " + (problem[0][:160] if problem else "See Errors"))
            if not self.following or not self.tail_output:
                newer = sum(r.sequence > request.sequence for r in self.store.requests)
                notices.append(f"HOLD · {newer} newer requests · f resumes live following")
            if self.view == "prompt":
                notices.append("Recorded prompt · --prompt prints the last full prompt for the phone's selected generation mode")
            if request.source == "cloud" and request.request_id.startswith("cloud "):
                notices.append("Cloud snapshot · recorded after completion, not a live token stream")
            artifact = self.code_artifact(request) if self.view == "code" else None
            if artifact is not None:
                if artifact.sequence < request.sequence:
                    notices.append("last accepted source; generation in progress")
                notices.append(f"Assembled source · {artifact.source.upper()} · {artifact.request_id}")
            self.query_one("#notice", Static).update("\n".join(notices))
            kind = "program" if self.view == "code" else request.kind
            syntax_view = self.view == "reply" or (self.view == "code" and artifact is not None)
            raw = {
                "code": self.code_content(request),
                "reply": request.reply or "Waiting for output…",
                "prompt": request.prompt or "No prompt excerpt recorded.",
                "problem": request.problem or "No compiler errors or repair checks recorded.",
                "metrics": self.metric_details(request),
                "reasoning": request.reasoning or "No reasoning recorded.",
                "tools": request.tool_calls or "No tool activity recorded.",
            }[self.view]
            artifact_key = (artifact.sequence, artifact.source) if artifact is not None else None
            key = (request.sequence, self.view, raw, self.search_term, self.syntax_enabled, kind,
                   request.source, self.dark_mode, artifact_key)
            if key != self._body_key:
                self._body_key = key
                self._syntax_pending = None
                clean = sanitize(raw).expandtabs(4)
                context = (request.sequence, request.source, self.view, self.syntax_enabled, kind,
                           self.dark_mode, artifact_key)
                if context != self._syntax_context or not clean.startswith(self._syntax_latest):
                    self._syntax_generation += 1
                    self._syntax_cache = None
                self._syntax_context = context
                self._syntax_latest = clean
                if syntax_view and self.syntax_enabled and len(clean) <= 8192:
                    text = reply_text(clean, kind, self.dark_mode)
                    self._syntax_cache = text.copy()
                else:
                    text = cached_reply_text(self._syntax_cache, clean) if self._syntax_cache is not None else Text(
                        clean, overflow="fold", no_wrap=False)
                    if syntax_view and self.syntax_enabled:
                        self._syntax_pending = (self._syntax_generation, clean, kind, self.dark_mode)
                        if self._syntax_task is None or self._syntax_task.done():
                            self._syntax_task = asyncio.create_task(self.render_syntax())
                if self.view == "problem" and request.problem:
                    text.stylize(self.color("error"))
                if self.search_term:
                    text.highlight_words([self.search_term], style=self.search_style, case_sensitive=False)
                self.query_one("#body", Static).update(text)
                pane = self.query_one("#content-scroll", ContentScroll)
                pane.border_title = {
                    "code": "ASSEMBLED SOURCE", "reply": "OUTPUT", "prompt": "RECORDED PROMPT", "problem": "REPAIR DIAGNOSTICS",
                    "metrics": "MEASUREMENTS", "reasoning": "REASONING", "tools": "TOOL ACTIVITY",
                }[self.view]
                if self._selection_changed:
                    pane.scroll_home(animate=False)
                    self._selection_changed = False
                if self.tail_output and self.view in ("code", "reply", "reasoning", "tools"):
                    self.call_after_refresh(pane.scroll_end, animate=False, x_axis=False)
            self.refresh_metrics()

        async def render_syntax(self) -> None:
            while self._syntax_pending is not None:
                generation, clean, kind, dark = self._syntax_pending
                self._syntax_pending = None
                snapshot = await asyncio.to_thread(reply_text, clean, kind, dark)
                if generation != self._syntax_generation or dark != self.dark_mode or not self._syntax_latest.startswith(clean):
                    continue
                self._syntax_cache = snapshot
                text = cached_reply_text(snapshot, self._syntax_latest)
                if self.search_term:
                    text.highlight_words([self.search_term], style=self.search_style, case_sensitive=False)
                self.query_one("#body", Static).update(text)
                self.call_after_refresh(self.anchor_output)

        def metric_details(self, request: Request) -> str:
            if request.kind == "assembled source":
                return (f"Source: {request.source}\nFinal source marker · {request.status}\n\n"
                        "Assembled program, not a model request. No model token or timing measurements.")
            cache_label = "Reused prefix" if request.cache_kind == "kept" else "Provider cached input"
            rows = [
                ("Source", request.source), ("Model", request.model or "Not recorded"),
                ("Status", request.status), ("Finish", request.finish or "In progress"),
                ("Input tokens", number(request.input_tokens)),
                (cache_label, number(request.cached_tokens)),
                ("Output tokens", number(request.output_tokens)),
                ("Output budget", number(request.token_limit)),
                ("Prompt characters", number(request.prompt_chars)),
            ]
            if request.source == "local":
                rows.extend([
                    ("Native prefill", duration(request.prefill_ms)),
                    ("Native decode", duration(request.decode_ms)),
                    ("Native total", duration(request.elapsed_ms)),
                    ("Native decode speed", f"{request.tokens_per_second:.1f} tok/s" if request.tokens_per_second is not None else "—"),
                ])
            else:
                rows.append(("Provider request time", duration(request.elapsed_ms)))
            return "\n".join(f"{name}: {value}" for name, value in rows) + (
                "\n\n— means not reported. Log arrival time is not model latency.\n"
                "Native timings exclude queue/model loading; local kept tokens are not provider cache hits.\n"
                "No estimated token counts or completion percentages.\n\nRecorded summary:\n" + (request.summary or "Not finished yet.")
            )

        def refresh_metrics(self) -> None:
            request = self.request()
            if request is None:
                return
            if request.kind == "assembled source":
                self.query_one("#metrics", Static).update(
                    f"FINAL SOURCE MARKER · {request.source.upper()} · {request.status.upper()} · not a model request")
                return
            if request.finish is None:
                elapsed = time.monotonic() - request.observed_at
                phase = "Receiving output" if request.first_output_at is not None else "Waiting for output"
                value = f"{phase} · observed {elapsed:.1f} s · tokens and timings reported on completion"
            else:
                value = (f"IN {number(request.input_tokens)} · {request.cache_kind or 'CACHE'} {number(request.cached_tokens)}"
                         f" · OUT {number(request.output_tokens)}\n")
                if request.source == "local":
                    rate = f" · {request.tokens_per_second:.1f} tok/s" if request.tokens_per_second is not None else ""
                    value += (f"PREFILL {duration(request.prefill_ms)} · DECODE {duration(request.decode_ms)}"
                              f" · TOTAL {duration(request.elapsed_ms)}{rate}")
                else:
                    value += f"PROVIDER REQUEST TIME {duration(request.elapsed_ms)}"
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
            if self.view in ("code", "reply", "reasoning", "tools"):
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

        def action_theme(self) -> None:
            self.dark_mode = not self.dark_mode
            self.theme = "github-dark" if self.dark_mode else "github-light"
            self.refresh_view()

        def action_syntax(self) -> None:
            self.syntax_enabled = not self.syntax_enabled
            self.refresh_view()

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
            pane = self.query_one("#content-scroll", ContentScroll)
            body = self.query_one("#body", Static)
            wrapped = cast(Content, body.visual).without_spans.wrap(max(1, body.size.width))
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
            self.notify("Tab: switch focus · 7: Code · 1–4: Reply/Prompt/Errors/Metrics · 5: Reasoning · 6: Tools\n"
                        "[ / ]: requests · h: history · f: follow\n"
                        "Scroll up: hold output · /: find · s: syntax · t: GitHub light/dark · q: quit monitor, not the model\n"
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
