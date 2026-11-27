from __future__ import annotations

import asyncio
import math
import os
import re
import shlex
import signal
from collections.abc import Callable
from dataclasses import dataclass

from local_live import LiveStore


PHONE_DIR = "/data/app/el2/100/base/com.vera.probe.dyn/haps/entry/files/vera"
_LIVE_PATH = shlex.quote(PHONE_DIR + "/local-live.txt")
_PROMPT_PATH = shlex.quote(PHONE_DIR + "/local-prompt.txt")
_MAX_CHUNK = 65536
_COMMAND_TIMEOUT = 8.0
_CLEANUP_TIMEOUT = 1.0
_ANCHOR_SIZE = 64


class _FileChanged(RuntimeError):
    pass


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
        snapshot = await self._stat(_PROMPT_PATH)
        if snapshot is None:
            return b"No request yet...\n"
        output = bytearray()
        while len(output) < snapshot.size:
            output.extend(
                await self._checked_read(
                    _PROMPT_PATH, len(output), snapshot.size - len(output),
                    snapshot, bytes(output[-_ANCHOR_SIZE:]),
                )
            )
        if await self._stat(_PROMPT_PATH) != snapshot:
            raise RuntimeError("Prompt changed while reading; retry the prompt command")
        return bytes(output)

    async def run(
        self, store: LiveStore, on_data: Callable[[bytes], None] | None = None
    ) -> None:
        previous: _Snapshot | None = None
        offset: int | None = None
        anchor = b""
        while True:
            try:
                await self._ensure_phone()
                snapshot = await self._stat(_LIVE_PATH)
                if snapshot is None:
                    if previous is not None:
                        store.restart()
                        offset = 0
                        anchor = b""
                    previous = None
                    store.set_connection("Connected; waiting for first request")
                else:
                    if previous is not None and snapshot.replaced(previous):
                        store.restart()
                        offset = 0
                        anchor = b""
                    if offset is None:
                        candidate = 0 if self.all_requests else await self._start_offset(snapshot.size)
                        located = await self._stat(_LIVE_PATH)
                        if located is None or located.replaced(snapshot):
                            raise RuntimeError("Live log changed while locating the last request; retrying")
                        offset = candidate
                    previous = snapshot
                    store.set_connection("Connected; following live requests")
                    if offset == snapshot.size:
                        await self._checked_read(_LIVE_PATH, offset, 0, snapshot, anchor)
                    while offset < snapshot.size:
                        raw = await self._checked_read(
                            _LIVE_PATH, offset, snapshot.size - offset, snapshot, anchor
                        )
                        store.feed(raw)
                        offset += len(raw)
                        anchor = (anchor + raw)[-_ANCHOR_SIZE:]
                        if on_data is not None:
                            on_data(raw)
            except _FileChanged as error:
                store.restart()
                previous = None
                offset = 0
                anchor = b""
                store.set_connection(f"Connected; {error}")
            except RuntimeError as error:
                store.set_connection(f"Disconnected; {error}")
            await asyncio.sleep(self.poll_interval)
