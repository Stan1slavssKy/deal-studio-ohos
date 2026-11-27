from __future__ import annotations

import codecs
import io
import re
import time
from dataclasses import dataclass, field
from typing import Any


MAX_FIELD_CHARS = 262144
MAX_MARKER_CHARS = 16384
TRUNCATION_MARKER = "\n[truncated]\n"
_TEXT_FIELDS = frozenset(("prompt", "problem", "reply"))
_ROLES = ("system", "user", "assistant", "tool")
_HEADERS = ("======== request ", "======== cloud ")
_MARKERS = (
    *_HEADERS,
    *(f"--- {role}: " for role in _ROLES),
    "--- problem:",
    "--- reply:",
    "--- end: ",
    "(the file started again)",
)
_NUMBER = r"(?<![0-9.])([0-9]{1,18}(?:\.[0-9]{1,18})?)"


def sanitize(text: str) -> str:
    result: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        code = ord(char)
        if char == "\x1b" or char in "\x90\x98\x9b\x9d\x9e\x9f":
            if char == "\x1b":
                index += 1
                if index == len(text):
                    break
                command = text[index]
                index += 1
            else:
                command = {"\x90": "P", "\x98": "X", "\x9b": "[", "\x9d": "]", "\x9e": "^", "\x9f": "_"}[char]
                index += 1
            if command == "[":
                while index < len(text):
                    final = ord(text[index])
                    index += 1
                    if 0x40 <= final <= 0x7E:
                        break
            elif command in ("]", "P", "X", "^", "_"):
                while index < len(text):
                    if text[index] in "\x07\x9c":
                        index += 1
                        break
                    if text.startswith("\x1b\\", index):
                        index += 2
                        break
                    index += 1
            elif 0x20 <= ord(command) <= 0x2F:
                while index < len(text) and 0x20 <= ord(text[index]) <= 0x2F:
                    index += 1
                if index < len(text):
                    index += 1
            continue
        if char in "\n\t" or (code >= 0x20 and not 0x7F <= code <= 0x9F):
            result.append(char)
        index += 1
    return "".join(result)


@dataclass
class Request:
    sequence: int
    request_id: str = ""
    kind: str = ""
    turn: str = ""
    source: str = "local"
    model: str | None = None
    time_label: str = ""
    prompt_chars: int | None = None
    token_limit: int | None = None
    prompt: str = ""
    problem: str = ""
    reply: str = ""
    finish: str | None = None
    summary: str = ""
    input_tokens: int | None = None
    cached_tokens: int | None = None
    cache_kind: str | None = None
    output_tokens: int | None = None
    prefill_ms: float | None = None
    decode_ms: float | None = None
    elapsed_ms: float | None = None
    tokens_per_second: float | None = None
    observed_at: float = field(default_factory=time.monotonic)
    first_output_at: float | None = None
    ended_at: float | None = None
    _buffers: dict[str, io.StringIO] = field(default_factory=dict, init=False, repr=False, compare=False)
    _truncated: set[str] = field(default_factory=set, init=False, repr=False, compare=False)

    def __getattribute__(self, name: str) -> Any:
        if name in _TEXT_FIELDS:
            buffers = object.__getattribute__(self, "__dict__").get("_buffers", {})
            if name in buffers:
                return buffers[name].getvalue()
        return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _TEXT_FIELDS:
            state = object.__getattribute__(self, "__dict__")
            buffers = state.get("_buffers")
            if buffers is not None:
                buffers.pop(name, None)
                state["_truncated"].discard(name)
        object.__setattr__(self, name, value)

    @property
    def status(self) -> str:
        if self.finish is not None:
            return {
                "stop": "done",
                "tool_calls": "done",
                "end_turn": "done",
                "length": "limit",
                "limit": "limit",
                "cancelled": "cancelled",
                "canceled": "cancelled",
                "error": "error",
                "interrupted": "interrupted",
                "content_filter": "blocked",
            }.get(self.finish, "unknown")
        if self.ended_at is not None:
            return "unknown"
        return "writing" if self.first_output_at is not None or self.reply else "waiting"

    def _append(self, name: str, text: str) -> bool:
        if not text or name in self._truncated:
            return False
        buffer = self._buffers.get(name)
        if buffer is None:
            initial = str(object.__getattribute__(self, name))
            buffer = io.StringIO()
            buffer.write(initial)
            self._buffers[name] = buffer
        available = max(0, MAX_FIELD_CHARS - len(TRUNCATION_MARKER) - buffer.tell())
        buffer.write(text[:available])
        if len(text) > available:
            buffer.write(TRUNCATION_MARKER)
            self._truncated.add(name)
        return True


class LiveStore:
    def __init__(self, max_requests: int = 200) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be positive")
        self.max_requests = max_requests
        self.requests: list[Request] = []
        self.current: Request | None = None
        self.revision = 0
        self.connection = "Waiting for source"
        self._sequence = 0
        self._reset_parser()

    def _reset_parser(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending = io.StringIO()
        self._plain = False
        self._locked = False
        self._section: str | None = None
        self._ended = False

    def set_connection(self, text: str) -> None:
        text = sanitize(text)
        if self.connection != text:
            self.connection = text
            self.revision += 1

    def _interrupt(self) -> None:
        if self.current is not None and self.current.finish is None:
            self.current.finish = "interrupted"
            self.current.ended_at = time.monotonic()
            self.revision += 1

    def restart(self) -> None:
        self._interrupt()
        self._reset_parser()

    def feed(self, data: bytes) -> None:
        if self._ended:
            self.restart()
        self._consume(self._decoder.decode(data))

    def end_stream(self) -> None:
        if self._ended:
            return
        self._consume(self._decoder.decode(b"", final=True))
        if self._pending.tell():
            self._dispatch(self._pending.getvalue(), False)
        self._pending = io.StringIO()
        self._interrupt()
        self._section = None
        self._ended = True

    def _consume(self, text: str) -> None:
        start = 0
        while start < len(text):
            end = text.find("\n", start)
            if end < 0:
                self._piece(text[start:], False)
                break
            self._piece(text[start:end], True)
            start = end + 1

    def _potential(self, text: str) -> bool:
        for marker in _MARKERS:
            if marker.startswith(text):
                return True
            if not text.startswith(marker):
                continue
            if marker in _HEADERS:
                rest = text[len(marker):]
                if re.match(r"[0-9]+\s*·", rest):
                    self._locked = True
                    return True
                return len(rest) <= 128 and re.fullmatch(r"[0-9]+\s*", rest) is not None
            if marker.endswith(": "):
                self._locked = True
                return True
        return False

    def _piece(self, text: str, newline: bool) -> None:
        if self._plain:
            self._body(text + ("\n" if newline else ""))
        else:
            room = MAX_MARKER_CHARS - self._pending.tell()
            self._pending.write(text[:room])
            overflow = text[room:]
            if not self._locked and not self._potential(self._pending.getvalue()):
                self._plain = True
                self._body(self._pending.getvalue() + overflow + ("\n" if newline else ""))
                self._pending = io.StringIO()
            elif newline or overflow:
                line = self._pending.getvalue()
                if overflow and line.startswith("--- end: "):
                    line += TRUNCATION_MARKER
                self._dispatch(line, newline and not overflow)
                self._pending = io.StringIO()
                if overflow:
                    self._plain = True
                    self._body(overflow + ("\n" if newline else ""))
        if newline:
            self._pending = io.StringIO()
            self._plain = False
            self._locked = False

    def _body(self, text: str) -> None:
        request = self.current
        if request is None or request.finish is not None or self._section is None:
            return
        if self._section == "reply" and text and request.first_output_at is None:
            request.first_output_at = time.monotonic()
            self.revision += 1
        if request._append(self._section, text):
            self.revision += 1

    def _dispatch(self, line: str, newline: bool) -> None:
        if line == "(the file started again)":
            self._interrupt()
            self._section = None
            return
        if self._header(line):
            return
        request = self.current
        if request is None or request.finish is not None:
            return
        if line.startswith("--- end: "):
            self._finish(line[len("--- end: "):])
            return
        if line == "--- reply:":
            self._section = "reply"
            return
        if line == "--- problem:":
            self._section = "problem"
            return
        for role in _ROLES:
            marker = f"--- {role}: "
            if line.startswith(marker):
                self._section = "prompt"
                self._body(f"{role}: " + line[len(marker):] + ("\n" if newline else ""))
                return
        self._body(line + ("\n" if newline else ""))

    def _header(self, line: str) -> bool:
        parts = [part.strip() for part in sanitize(line).split("·")]
        identity = re.fullmatch(r"======== (request|cloud) ([0-9]+)", parts[0])
        if identity is None or len(parts) < 4 or not all(parts[1:4]):
            return False
        self._interrupt()
        self._sequence += 1
        source = "cloud" if identity[1] == "cloud" else "local"
        kind = parts[1]
        model: str | None = None
        cloud_kind = re.fullmatch(r"(.*?) \((.*), cloud\)", kind)
        if source == "cloud" and cloud_kind is not None:
            kind, model = cloud_kind.groups()
        request = Request(
            sequence=self._sequence,
            request_id=f"{identity[1]} {identity[2]}",
            kind=kind,
            turn=parts[2],
            source=source,
            model=model,
            time_label=parts[3],
            observed_at=time.monotonic(),
        )
        for part in parts[4:]:
            prompt = re.fullmatch(r"prompt ([0-9]+) chars", part)
            limit = re.fullmatch(r"up to ([0-9]+) tokens", part)
            if prompt is not None and len(prompt[1]) <= 18:
                request.prompt_chars = int(prompt[1])
            if limit is not None and len(limit[1]) <= 18:
                request.token_limit = int(limit[1])
        self.requests.append(request)
        del self.requests[:-self.max_requests]
        self.current = request
        self._section = "prompt"
        self.revision += 1
        return True

    def _finish(self, summary: str) -> None:
        request = self.current
        if request is None:
            return
        request.summary = summary
        request.finish = sanitize(summary.partition(",")[0]).strip() or "unknown"
        request.ended_at = time.monotonic()
        incoming = re.search(r"\b([0-9]{1,18}) tokens in\b", summary)
        cached = re.search(r"\(([0-9]{1,18}) (kept|cached)\b", summary)
        outgoing = re.search(r"\b([0-9]{1,18}) out\b", summary)
        if incoming is not None:
            request.input_tokens = int(incoming[1])
        if cached is not None:
            request.cached_tokens = int(cached[1])
            request.cache_kind = cached[2]
        if outgoing is not None:
            request.output_tokens = int(outgoing[1])
        if request.source == "local":
            prefill = re.search(r"\bprefill " + _NUMBER + r" ms\b", summary)
            decode = re.search(r"\bout \(" + _NUMBER + r" ms\b", summary)
            rate = re.search(_NUMBER + r" tok/s\b", summary)
            if prefill is not None:
                request.prefill_ms = float(prefill[1])
            if decode is not None:
                request.decode_ms = float(decode[1])
            if rate is not None:
                request.tokens_per_second = float(rate[1])
            if request.prefill_ms is not None and request.decode_ms is not None:
                request.elapsed_ms = request.prefill_ms + request.decode_ms
        else:
            elapsed = re.search(r"\bout, " + _NUMBER + r" ms\b", summary)
            if elapsed is not None:
                request.elapsed_ms = float(elapsed[1])
        self._section = None
        self.revision += 1
