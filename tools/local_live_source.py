from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shlex
import signal
from collections.abc import Callable
from dataclasses import dataclass

from local_live import MAX_JSON_LINE_BYTES, MAX_MARKER_CHARS, LiveStore


PHONE_DIR = "/data/app/el2/100/base/com.vera.probe.dyn/haps/entry/files/vera"
_LIVE_PATH = shlex.quote(PHONE_DIR + "/local-live.txt")
_PROMPT_PATH = shlex.quote(PHONE_DIR + "/local-prompt.txt")
_MODE_PATH = shlex.quote(PHONE_DIR + "/generation-mode.json")
_MODE_FILES = {
    "deepseek": ("cloud-live.jsonl", "cloud-prompt.txt"),
    "local": ("local-live.jsonl", "local-prompt.txt"),
    "server": ("server-live.jsonl", "server-prompt.txt"),
}
_MAX_MARKER = 1024
_MAX_JSON_LINE = MAX_JSON_LINE_BYTES
_MAX_JSON_SCAN = 4 * 1024 * 1024
_MAX_CHUNK = 65536
_COMMAND_TIMEOUT = 8.0
_CLEANUP_TIMEOUT = 1.0
_ANCHOR_SIZE = 64


class _FileChanged(RuntimeError):
    pass


class _ModeChanged(RuntimeError):
    pass


@dataclass(frozen=True)
class _Selection:
    mode: str
    log: str
    prompt: str

    @property
    def status(self) -> str:
        status = f"mode={self.mode}, log={self.log.rsplit('/', 1)[-1]}"
        if self.mode == "legacy":
            status += "; generation-mode.json missing: rebuilt-app-needed for automatic mode selection; legacy local-live.txt fallback"
        return status


@dataclass
class _Bookmark:
    previous: _Snapshot | None = None
    offset: int | None = None
    anchor: bytes = b""
    pending: bytes = b""
    dropping: bool = False

    def lines(self, raw: bytes) -> bytes:
        output = bytearray()
        start = 0
        while start < len(raw):
            end = raw.find(b"\n", start)
            complete = end >= 0
            stop = end if complete else len(raw)
            piece = raw[start:stop]
            if not self.dropping:
                if len(self.pending) + len(piece) > _MAX_JSON_LINE:
                    self.pending = b""
                    self.dropping = True
                elif complete:
                    output.extend(self.pending)
                    output.extend(piece)
                    output.append(10)
                    self.pending = b""
                else:
                    self.pending += piece
            if complete:
                self.dropping = False
            start = stop + 1
        return bytes(output)

    def reset(self) -> None:
        self.previous = None
        self.offset = 0
        self.anchor = b""
        self.pending = b""
        self.dropping = False


@dataclass(frozen=True)
class _Snapshot:
    inode: int
    size: int
    mtime: int

    def replaced(self, previous: _Snapshot) -> bool:
        return (
            self.inode != previous.inode
            or self.size < previous.size
            or (self.mtime != previous.mtime and self.size <= previous.size)
        )


def _kill_group(process: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def _reap(launch: asyncio.Task[asyncio.subprocess.Process]) -> None:
    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.wait_for(asyncio.shield(launch), _CLEANUP_TIMEOUT)
        _kill_group(process)

        async def drain() -> None:
            if process is not None:
                if process.stdout is not None:
                    while await process.stdout.read(_MAX_CHUNK):
                        pass
                await process.wait()

        await asyncio.wait_for(drain(), _CLEANUP_TIMEOUT)
    except (OSError, asyncio.TimeoutError):
        if process is not None:
            _kill_group(process)
        else:
            def reap_late(task: asyncio.Task[asyncio.subprocess.Process]) -> None:
                if not task.cancelled() and task.exception() is None:
                    _kill_group(task.result())
                    asyncio.create_task(_reap(task))

            launch.add_done_callback(reap_late)


def _json_boundary(line: bytes) -> tuple[str, str, bool] | None:
    if len(line) > _MAX_JSON_LINE:
        return None
    try:
        event = json.loads(line.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(event, dict):
        return None
    identity = event.get("id")
    if not isinstance(identity, str) or not identity.strip() or len(identity) > MAX_MARKER_CHARS:
        return None
    seq = event.get("seq")
    if "seq" in event and (type(seq) is not int or not 0 <= seq <= 10**18):
        return None
    action = event.get("event")
    if action == "begin":
        if (
            (seq is not None and seq != 0)
            or event.get("source") not in ("local", "cloud", "server")
            or not all(isinstance(event.get(key), str) for key in ("kind", "model", "turn", "time", "prompt"))
        ):
            return None
    elif action == "delta":
        if event.get("channel") not in ("content", "reasoning", "tool") or not isinstance(event.get("text"), str):
            return None
    elif action != "end" or not isinstance(event.get("finish"), str):
        return None
    return action, identity, action == "begin" and event["kind"] == "assembled source"


class PhoneSource:
    def __init__(
        self,
        hdc: str,
        phone: str | None = None,
        all_requests: bool = False,
        poll_interval: float = 0.5,
    ) -> None:
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("poll_interval must be positive and finite")
        if phone is not None and (not phone or any(ord(char) < 33 for char in phone)):
            raise ValueError("phone must be a nonempty target identifier")
        self.hdc = hdc
        self.phone = phone
        self.all_requests = all_requests
        self.poll_interval = poll_interval

    async def command(self, *args: str) -> bytes:
        target = ("-t", self.phone) if self.phone is not None else ()
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                self.hdc,
                *target,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=_MAX_CHUNK,
                start_new_session=True,
            )
        )

        async def collect() -> bytes:
            process = await asyncio.shield(launch)
            if process.stdout is None:
                raise RuntimeError("hdc stdout is unavailable")
            output = bytearray()
            while True:
                chunk = await process.stdout.read(_MAX_CHUNK + 1 - len(output))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > _MAX_CHUNK:
                    raise RuntimeError("hdc output exceeded the 64 KiB limit")
            status = await process.wait()
            if status != 0:
                raise RuntimeError(f"hdc command failed (exit status {status})")
            return bytes(output)

        try:
            try:
                return await asyncio.wait_for(collect(), timeout=_COMMAND_TIMEOUT)
            except asyncio.TimeoutError:
                raise RuntimeError("hdc command timed out after 8 seconds") from None
            except FileNotFoundError:
                raise RuntimeError("hdc executable not found; check its configured path") from None
            except PermissionError:
                raise RuntimeError("hdc executable permission denied") from None
            except OSError:
                raise RuntimeError("hdc subprocess could not be started or read") from None
        finally:
            cleanup = asyncio.create_task(_reap(launch))
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup.result()
            if cancelled:
                raise asyncio.CancelledError

    async def _ensure_phone(self) -> None:
        if self.phone is not None:
            return
        raw = await self.command("list", "targets")
        lines = raw.splitlines()
        targets = [line.strip() for line in lines if line.strip()]
        if not targets or targets == [b"[Empty]"]:
            raise RuntimeError("No phone connected; waiting for one target")
        if any(re.fullmatch(rb"[!-~]{1,256}", target) is None for target in targets):
            raise RuntimeError("Invalid hdc target list; check the phone connection")
        if len(targets) != 1:
            raise RuntimeError("Multiple phones connected; select a phone explicitly")
        self.phone = targets[0].decode("ascii")

    async def _stat(self, path: str) -> _Snapshot | None:
        raw = await self.command(
            "shell",
            f"if [ -f {path} ]; then stat -c '%i %s %Y' {path}; "
            f"elif [ ! -e {path} ]; then printf 'missing\\n'; else exit 1; fi",
        )
        if raw.strip() == b"missing":
            return None
        match = re.fullmatch(rb"([0-9]{1,20}) ([0-9]{1,20}) (-?[0-9]{1,20})\r?\n?", raw)
        if match is None:
            raise RuntimeError("Invalid remote file metadata; check the phone connection")
        return _Snapshot(*(int(part) for part in match.groups()))

    async def _selection(self) -> _Selection:
        raw = await self.command(
            "shell",
            f"if [ -f {_MODE_PATH} ]; then printf 'present\\n'; head -c {_MAX_MARKER + 1} {_MODE_PATH}; "
            f"elif [ ! -e {_MODE_PATH} ]; then printf 'missing\\n'; else exit 1; fi",
        )
        if raw in (b"missing\n", b"missing\r\n"):
            return _Selection("legacy", _LIVE_PATH, _PROMPT_PATH)
        prefix, separator, raw = raw.partition(b"\n")
        if prefix.rstrip(b"\r") != b"present" or not separator or not 0 < len(raw) <= _MAX_MARKER:
            raise RuntimeError("Invalid generation-mode.json: expected a version 1 mode marker of at most 1024 bytes")
        try:
            descriptor = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise RuntimeError("Invalid generation-mode.json: expected version 1 and a known mode") from None
        if (
            not isinstance(descriptor, dict)
            or type(descriptor.get("version")) is not int
            or descriptor["version"] != 1
            or not isinstance(descriptor.get("mode"), str)
            or descriptor["mode"] not in _MODE_FILES
        ):
            raise RuntimeError("Invalid generation-mode.json: expected version 1 and deepseek, local or server")
        mode = descriptor["mode"]
        log, prompt = _MODE_FILES[mode]
        return _Selection(mode, shlex.quote(PHONE_DIR + "/" + log), shlex.quote(PHONE_DIR + "/" + prompt))

    async def _require_selection(self, selected: _Selection) -> None:
        if await self._selection() != selected:
            raise _ModeChanged("Generation mode changed; selecting the active log")

    async def _json_start_offset(self, snapshot: _Snapshot, selected: _Selection) -> int:
        offset = snapshot.size
        suffix = b""
        suffix_size = 0
        suffix_complete = False
        lower = max(0, snapshot.size - _MAX_JSON_SCAN)
        earliest: int | None = None
        artifact: int | None = None
        ended: set[str] = set()
        unresolved: set[str] = set()
        while offset and (offset > lower or earliest is None or unresolved):
            await self._require_selection(selected)
            start = max(lower if offset > lower else 0, offset - _MAX_CHUNK)
            output = bytearray()
            while len(output) < offset - start:
                await self._require_selection(selected)
                output.extend(await self._checked_read(
                    selected.log, start + len(output), offset - start - len(output),
                    snapshot, bytes(output[-_ANCHOR_SIZE:]),
                ))
            raw = bytes(output)
            lines = raw.split(b"\n")
            position = start + len(raw)
            for index in range(len(lines) - 1, 0, -1):
                line = lines[index]
                position -= len(line) + 1
                if index == len(lines) - 1:
                    if not suffix_complete or len(line) + suffix_size > _MAX_JSON_LINE:
                        continue
                    line += suffix
                boundary = _json_boundary(line)
                if boundary is None:
                    continue
                action, identity, assembled = boundary
                if action == "end":
                    ended.add(identity)
                    unresolved.discard(identity)
                elif action == "delta":
                    if identity not in ended:
                        unresolved.add(identity)
                else:
                    unresolved.discard(identity)
                    if earliest is None or identity not in ended:
                        earliest = position + 1
                    if artifact is None and assembled and identity in ended:
                        artifact = position + 1
            if len(lines) > 1:
                suffix_size = len(lines[0])
                suffix = lines[0]
                suffix_complete = True
            else:
                suffix_size += len(raw)
                suffix = raw + suffix if suffix_size <= _MAX_JSON_LINE else b""
            offset = start
            if earliest is not None and artifact is not None and not unresolved:
                break
        if offset == 0 and suffix_complete:
            boundary = _json_boundary(suffix) if suffix_size <= _MAX_JSON_LINE else None
            if boundary is not None:
                action, identity, assembled = boundary
                if action == "begin":
                    if earliest is None or identity not in ended:
                        earliest = 0
                    if artifact is None and assembled and identity in ended:
                        artifact = 0
        if earliest is not None:
            return min(earliest, artifact) if artifact is not None else earliest
        return 0

    async def _start_offset(self, size: int) -> int:
        raw = await self.command(
            "shell",
            f"matches=$(LC_ALL=C grep -b -E '^======== (request|cloud) ' {_LIVE_PATH}); "
            'status=$?; if [ "$status" -gt 1 ]; then exit "$status"; '
            'elif [ "$status" -eq 1 ]; then printf \'none\\n\'; '
            'else printf \'%s\\n\' "$matches" | tail -n 1 | cut -d: -f1; fi',
        )
        if raw.strip() == b"none":
            return 0
        if re.fullmatch(rb"[0-9]{1,20}\r?\n?", raw) is None:
            raise RuntimeError("Invalid request header offset; waiting to retry")
        offset = int(raw)
        if offset > size:
            raise RuntimeError("Live log changed while locating the last request; retrying")
        return offset

    async def _read(self, path: str, offset: int, count: int) -> bytes:
        count = min(count, _MAX_CHUNK)
        raw = await self.command(
            "shell", f"tail -c +{offset + 1} {path} | head -c {count}"
        )
        if not raw or len(raw) > count:
            raise RuntimeError("Remote file read was empty or invalid; waiting to retry")
        return raw

    async def _read_exact(self, path: str, offset: int, count: int) -> bytes:
        output = bytearray()
        while len(output) < count:
            output.extend(await self._read(path, offset + len(output), count - len(output)))
        return bytes(output)

    async def _checked_read(
        self, path: str, offset: int, count: int, snapshot: _Snapshot, anchor: bytes
    ) -> bytes:
        before = await self._stat(path)
        if before is None or before.replaced(snapshot):
            raise _FileChanged("Remote file rotated while reading; restarting")
        if anchor and await self._read_exact(path, offset - len(anchor), len(anchor)) != anchor:
            raise _FileChanged("Remote file content changed; restarting")
        raw = await self._read(path, offset, count) if count else b""
        if raw and await self._read_exact(path, offset, len(raw)) != raw:
            raise _FileChanged("Remote file content changed during read; restarting")
        if anchor and await self._read_exact(path, offset - len(anchor), len(anchor)) != anchor:
            raise _FileChanged("Remote file content changed during read; restarting")
        after = await self._stat(path)
        if after is None or after.replaced(before):
            raise _FileChanged("Remote file rotated during read; restarting")
        return raw

    async def read_prompt(self) -> bytes:
        await self._ensure_phone()
        selected = await self._selection()
        snapshot = await self._stat(selected.prompt)
        if snapshot is None:
            await self._require_selection(selected)
            return b"No request yet...\n"
        output = bytearray()
        while len(output) < snapshot.size:
            await self._require_selection(selected)
            output.extend(
                await self._checked_read(
                    selected.prompt, len(output), snapshot.size - len(output),
                    snapshot, bytes(output[-_ANCHOR_SIZE:]),
                )
            )
        if await self._stat(selected.prompt) != snapshot:
            raise RuntimeError("Prompt changed while reading; retry the prompt command")
        await self._require_selection(selected)
        return bytes(output)

    async def run(
        self, store: LiveStore, on_data: Callable[[bytes], None] | None = None
    ) -> None:
        bookmarks: dict[_Selection, _Bookmark] = {}
        selected: _Selection | None = None
        bookmark = _Bookmark()
        last_output = b""
        while True:
            try:
                await self._ensure_phone()
                active = await self._selection()
                if active != selected:
                    if selected is not None:
                        store.restart()
                        if (
                            selected.mode == "legacy" and active.mode != "legacy"
                            and on_data is not None and last_output and not last_output.endswith(b"\n")
                        ):
                            on_data(b"\n")
                            last_output = b"\n"
                    selected = active
                    bookmark = bookmarks.setdefault(selected, _Bookmark())
                snapshot = await self._stat(selected.log)
                if snapshot is None:
                    if bookmark.previous is not None:
                        store.restart()
                        bookmark.reset()
                    store.set_connection(f"Connected; waiting for first request; {selected.status}")
                else:
                    if bookmark.previous is not None and snapshot.replaced(bookmark.previous):
                        store.restart()
                        bookmark.reset()
                    if bookmark.offset is None:
                        store.set_connection(f"Connected; locating latest request; {selected.status}")
                        if self.all_requests:
                            candidate = 0
                        elif selected.mode == "legacy":
                            candidate = await self._start_offset(snapshot.size)
                        else:
                            candidate = await self._json_start_offset(snapshot, selected)
                        located = await self._stat(selected.log)
                        if located is None or located.replaced(snapshot):
                            raise RuntimeError("Live log changed while locating the last request; retrying")
                        bookmark.offset = candidate
                    bookmark.previous = snapshot
                    store.set_connection(f"Connected; following live requests; {selected.status}")
                    if bookmark.offset == snapshot.size:
                        await self._checked_read(
                            selected.log, bookmark.offset, 0, snapshot, bookmark.anchor,
                        )
                    while bookmark.offset < snapshot.size:
                        await self._require_selection(selected)
                        raw = await self._checked_read(
                            selected.log, bookmark.offset, snapshot.size - bookmark.offset,
                            snapshot, bookmark.anchor,
                        )
                        await self._require_selection(selected)
                        if selected.mode == "legacy":
                            payload = raw
                        else:
                            payload = bookmark.lines(raw)
                        if payload:
                            store.feed(payload)
                        bookmark.offset += len(raw)
                        bookmark.anchor = (bookmark.anchor + raw)[-_ANCHOR_SIZE:]
                        if on_data is not None and payload:
                            on_data(payload)
                            last_output = payload[-1:]
            except _ModeChanged:
                continue
            except _FileChanged as error:
                store.restart()
                bookmark.reset()
                context = f"; {selected.status}" if selected is not None else ""
                store.set_connection(f"Connected; {error}{context}")
            except RuntimeError as error:
                context = f"; {selected.status}" if selected is not None else ""
                store.set_connection(f"Disconnected; {error}{context}")
            await asyncio.sleep(self.poll_interval)
