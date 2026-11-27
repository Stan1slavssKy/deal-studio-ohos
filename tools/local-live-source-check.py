from __future__ import annotations

import asyncio
import os
import re
import select
import sys
import unittest
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

from local_live import LiveStore
from local_live_source import PHONE_DIR, PhoneSource


LOCAL = "======== request 1 · screen · first · 12:00:00\n--- reply:\n世界\r\n".encode()
CLOUD = "======== cloud 2 · plan · first · 12:00:01\n--- reply:\ncafé\n".encode()


class RecordingStore(LiveStore):
    def __init__(self) -> None:
        super().__init__()
        self.restarts = 0
        self.connections: list[str] = []

    def restart(self) -> None:
        self.restarts += 1
        super().restart()

    def set_connection(self, text: str) -> None:
        self.connections.append(text)
        super().set_connection(text)


class FakeSource(PhoneSource):
    def __init__(self, data: bytes = LOCAL, all_requests: bool = False) -> None:
        super().__init__("fake-hdc", all_requests=all_requests, poll_interval=0.001)
        self.data: bytes | None = data
        self.prompt: bytes | None = None
        self.inode = 10
        self.mtime = 20
        self.targets = b"device-1\r\n"
        self.calls: list[tuple[str, ...]] = []
        self.pins: list[str | None] = []
        self.offsets: list[int] = []
        self.fail_read: int | None = None
        self.fail_header = False
        self.bad_stat = False
        self.short_read = 65536
        self.on_read: Callable[[int, int], None] | None = None
        self.on_stat: Callable[[], None] | None = None

    async def command(self, *args: str) -> bytes:
        self.calls.append(args)
        self.pins.append(self.phone)
        if args == ("list", "targets"):
            return self.targets
        if len(args) != 2 or args[0] != "shell":
            raise AssertionError(args)
        script = args[1]
        data = self.prompt if "local-prompt.txt" in script else self.data
        if "stat -c" in script:
            if self.bad_stat:
                return b"warning: private data\x1b[31m\n"
            if data is None:
                return b"missing\r\n"
            metadata = f"{self.inode} {len(data)} {self.mtime}\r\n".encode()
            if self.on_stat is not None:
                self.on_stat()
            return metadata
        if "grep -b" in script:
            if self.fail_header:
                self.fail_header = False
                raise RuntimeError("Header query failed")
            if data is None:
                raise RuntimeError("File disappeared")
            matches = list(re.finditer(rb"^======== (request|cloud) ", data, re.MULTILINE))
            return f"{matches[-1].start()}\r\n".encode() if matches else b"none\r\n"
        match = re.search(r"tail -c \+([0-9]+) .* \| head -c ([0-9]+)$", script)
        if match is None or data is None:
            raise RuntimeError("Remote read failed")
        offset, count = int(match[1]) - 1, int(match[2])
        self.offsets.append(offset)
        if offset == self.fail_read:
            self.fail_read = None
            raise RuntimeError("Read failed")
        self.assert_chunk(count)
        raw = data[offset:offset + min(count, self.short_read)]
        if self.on_read is not None:
            self.on_read(offset, count)
        return raw

    def assert_chunk(self, count: int) -> None:
        if not 0 < count <= 65536:
            raise AssertionError(count)


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def poll(
        self,
        source: FakeSource,
        store: RecordingStore,
        ticks: list[Callable[[], None]],
        on_data: Callable[[bytes], None] | None = None,
    ) -> None:
        remaining = iter(ticks)

        async def sleep(delay: float) -> None:
            self.assertEqual(delay, source.poll_interval)
            try:
                action = next(remaining)
            except StopIteration:
                raise asyncio.CancelledError from None
            action()

        with patch("local_live_source.asyncio.sleep", sleep):
            with self.assertRaises(asyncio.CancelledError):
                await source.run(store, on_data)

    async def test_last_header_local_and_cloud_byte_offsets(self) -> None:
        for first, last, expected in ((LOCAL, CLOUD, "cloud"), (CLOUD, LOCAL, "local")):
            with self.subTest(expected=expected):
                source = FakeSource(first + last)
                store = RecordingStore()
                output: list[bytes] = []
                await self.poll(source, store, [], output.append)
                self.assertEqual(b"".join(output), last)
                self.assertEqual(source.offsets, [len(first), len(first)])
                self.assertEqual(len(store.requests), 1)
                self.assertEqual(store.requests[0].source, expected)
                self.assertIsNone(source.pins[0])
                self.assertTrue(all(pin == "device-1" for pin in source.pins[1:]))

    async def test_retry_without_lost_bytes_and_bounded_initial_reads(self) -> None:
        payload = LOCAL + b"x" * 140000
        source = FakeSource(payload, all_requests=True)
        source.fail_read = 65536
        store = RecordingStore()
        output: list[bytes] = []
        await self.poll(source, store, [lambda: None], output.append)
        self.assertEqual(b"".join(output), payload)
        self.assertEqual(source.offsets.count(0), 2)
        self.assertEqual(source.offsets.count(65536), 3)
        self.assertEqual(source.offsets.count(131072), 2)
        self.assertTrue(any("Read failed" in text for text in store.connections))
        self.assertEqual(source.calls.count(("list", "targets")), 1)

    async def test_header_failure_retries_instead_of_skipping(self) -> None:
        source = FakeSource(LOCAL + CLOUD)
        source.fail_header = True
        store = RecordingStore()
        output: list[bytes] = []
        await self.poll(source, store, [lambda: None], output.append)
        self.assertEqual(b"".join(output), CLOUD)
        self.assertEqual(source.offsets, [len(LOCAL), len(LOCAL)])
        self.assertTrue(any("Header query failed" in text for text in store.connections))

    async def test_short_reads_preserve_utf8_and_crlf(self) -> None:
        source = FakeSource(LOCAL, all_requests=True)
        source.short_read = 1
        store = RecordingStore()
        output: list[bytes] = []
        await self.poll(source, store, [], output.append)
        self.assertEqual(b"".join(output), LOCAL)
        self.assertEqual(store.requests[0].reply, "世界\r\n")
        self.assertTrue(all(index in source.offsets for index in range(len(LOCAL))))

    async def test_rotation_truncation_and_same_size_rewrite(self) -> None:
        for kind in ("inode", "truncate", "rewrite"):
            with self.subTest(kind=kind):
                source = FakeSource(LOCAL + CLOUD, all_requests=True)
                store = RecordingStore()
                output: list[bytes] = []
                replacement = LOCAL if kind == "truncate" else CLOUD + LOCAL

                def rotate() -> None:
                    source.data = replacement
                    if kind == "inode":
                        source.inode += 1
                    if kind == "rewrite":
                        source.mtime += 1

                await self.poll(source, store, [rotate], output.append)
                self.assertEqual(b"".join(output), LOCAL + CLOUD + replacement)
                self.assertEqual(store.restarts, 1)
                self.assertEqual(source.offsets, [0, 0, 0, 0])

    async def test_same_inode_regrow_checks_consumed_anchor(self) -> None:
        for grown in (False, True):
            with self.subTest(grown=grown):
                source = FakeSource(LOCAL, all_requests=True)
                store = RecordingStore()
                output: list[bytes] = []
                replacement = LOCAL.replace("世界".encode(), b"abcdef")
                if grown:
                    replacement += CLOUD

                def rewrite() -> None:
                    source.data = replacement

                await self.poll(source, store, [rewrite, lambda: None], output.append)
                self.assertEqual(b"".join(output), LOCAL + replacement)
                self.assertEqual(store.restarts, 1)
                self.assertEqual(store.requests[0].reply, "世界\r\n")

    async def test_rotation_during_read_never_commits_mixed_data(self) -> None:
        for same_inode in (False, True):
            with self.subTest(same_inode=same_inode):
                source = FakeSource(LOCAL + b"x" * 70000, all_requests=True)
                store = RecordingStore()
                output: list[bytes] = []
                replacement = CLOUD + b"y" * 80000

                def rotate(offset: int, count: int) -> None:
                    source.on_read = None
                    source.data = replacement
                    if not same_inode:
                        source.inode += 1

                source.on_read = rotate
                await self.poll(source, store, [lambda: None], output.append)
                self.assertEqual(b"".join(output), replacement)
                self.assertEqual(len(store.requests), 1)
                self.assertEqual(store.requests[0].source, "cloud")
                self.assertEqual(store.restarts, 1)

    async def test_rotation_between_stat_and_first_read_discards_payload(self) -> None:
        source = FakeSource(LOCAL, all_requests=True)
        store = RecordingStore()
        output: list[bytes] = []
        calls = 0

        def rotate() -> None:
            nonlocal calls
            calls += 1
            if calls == 3:
                source.on_stat = None
                source.data = CLOUD + b"x" * 100
                source.inode += 1

        source.on_stat = rotate
        await self.poll(source, store, [lambda: None], output.append)
        self.assertEqual(b"".join(output), CLOUD + b"x" * 100)
        self.assertEqual(store.restarts, 1)
        self.assertEqual(len(store.requests), 1)

    async def test_rotation_after_partial_commit_restarts_without_bad_suffix(self) -> None:
        source = FakeSource(LOCAL + b"x" * 70000, all_requests=True)
        store = RecordingStore()
        output: list[bytes] = []
        replacement = CLOUD + b"y" * 90000

        def rotate(offset: int, count: int) -> None:
            if offset == 65536:
                source.on_read = None
                source.data = replacement

        source.on_read = rotate
        await self.poll(source, store, [lambda: None], output.append)
        self.assertEqual(b"".join(output), (LOCAL + b"x" * 70000)[:65536] + replacement)
        self.assertEqual(store.restarts, 1)
        self.assertEqual(source.offsets.count(0), 4)

    async def test_growth_during_read_commits_without_retry(self) -> None:
        source = FakeSource(LOCAL, all_requests=True)
        store = RecordingStore()
        output: list[bytes] = []

        def grow(offset: int, count: int) -> None:
            source.on_read = None
            source.data = LOCAL + CLOUD

        source.on_read = grow
        await self.poll(source, store, [lambda: None], output.append)
        self.assertEqual(b"".join(output), LOCAL + CLOUD)
        self.assertEqual(store.restarts, 0)
        self.assertEqual(source.offsets.count(0), 2)
        self.assertFalse(any("Disconnected" in text for text in store.connections))

    async def test_continuous_append_does_not_starve_reads(self) -> None:
        source = FakeSource(LOCAL + b"x" * 70000, all_requests=True)
        store = RecordingStore()
        output: list[bytes] = []
        boundaries: list[int] = []

        def grow() -> None:
            if source.data is not None:
                source.data += b"z"
                source.mtime += 1

        def boundary() -> None:
            self.assertIsNotNone(source.data)
            if source.data is not None:
                boundaries.append(len(source.data))
            self.assertEqual(len(b"".join(output)), len(LOCAL) + 70000)

        source.on_stat = grow
        source.on_read = lambda offset, count: grow()
        await self.poll(source, store, [boundary], output.append)
        self.assertEqual(len(b"".join(output)), boundaries[0])
        self.assertEqual(b"".join(output), (LOCAL + b"x" * 70000).ljust(boundaries[0], b"z"))
        self.assertEqual(store.restarts, 0)
        self.assertFalse(any("Disconnected" in text for text in store.connections))

    async def test_append_during_initial_header_lookup_is_accepted(self) -> None:
        source = FakeSource(LOCAL)
        store = RecordingStore()
        output: list[bytes] = []

        def append() -> None:
            source.on_stat = None
            source.data = LOCAL + b"more reply bytes\n"
            source.mtime += 1

        source.on_stat = append
        await self.poll(source, store, [], output.append)
        self.assertEqual(b"".join(output), LOCAL)
        self.assertEqual(store.restarts, 0)
        self.assertFalse(any("Disconnected" in text for text in store.connections))

    async def test_append_does_not_restart(self) -> None:
        source = FakeSource(LOCAL)
        store = RecordingStore()
        output: list[bytes] = []

        def append() -> None:
            source.data = LOCAL + CLOUD
            source.mtime += 1

        await self.poll(source, store, [append], output.append)
        self.assertEqual(b"".join(output), LOCAL + CLOUD)
        self.assertEqual(store.restarts, 0)

    async def test_reconnect_stays_pinned_and_detects_regression(self) -> None:
        source = FakeSource(LOCAL + CLOUD, all_requests=True)
        store = RecordingStore()
        output: list[bytes] = []

        def disconnect() -> None:
            source.bad_stat = True
            source.targets = b"other-phone\n"

        def reconnect() -> None:
            source.bad_stat = False
            source.data = LOCAL

        await self.poll(source, store, [disconnect, reconnect], output.append)
        self.assertEqual(b"".join(output), LOCAL + CLOUD + LOCAL)
        self.assertEqual(source.phone, "device-1")
        self.assertEqual(source.calls.count(("list", "targets")), 1)
        self.assertEqual(store.restarts, 1)
        self.assertNotIn("private data", " ".join(store.connections))

    async def test_missing_file_waits_then_reads_first_request(self) -> None:
        source = FakeSource()
        source.data = None
        store = RecordingStore()
        output: list[bytes] = []

        def create() -> None:
            source.data = CLOUD

        await self.poll(source, store, [create], output.append)
        self.assertIn("Connected; waiting for first request", store.connections)
        self.assertEqual(b"".join(output), CLOUD)
        self.assertFalse(any("Disconnected" in text for text in store.connections))

    async def test_disappeared_file_restarts_from_zero(self) -> None:
        source = FakeSource(LOCAL)
        store = RecordingStore()
        output: list[bytes] = []

        def remove() -> None:
            source.data = None

        def create() -> None:
            source.data = LOCAL + CLOUD

        await self.poll(source, store, [remove, create], output.append)
        self.assertEqual(b"".join(output), LOCAL + LOCAL + CLOUD)
        self.assertEqual(store.restarts, 1)

    async def test_no_targets_multiple_targets_and_malformed_metadata(self) -> None:
        for targets, status in (
            (b"[Empty]\r\n", "No phone"),
            (b"", "No phone"),
            (b"one\r\ntwo\r\n", "Multiple phones"),
            (b"bad target\x1b\n", "Invalid hdc target list"),
        ):
            with self.subTest(targets=targets):
                source = FakeSource()
                source.targets = targets
                store = RecordingStore()
                await self.poll(source, store, [])
                self.assertIn(status, store.connection)
                self.assertIsNone(source.phone)
                self.assertEqual(source.calls, [("list", "targets")])
        source = FakeSource()
        source.bad_stat = True
        store = RecordingStore()
        await self.poll(source, store, [])
        self.assertIn("Invalid remote file metadata", store.connection)
        self.assertEqual(source.offsets, [])

    async def test_discovery_recovers(self) -> None:
        source = FakeSource()
        source.targets = b"[Empty]\n"
        store = RecordingStore()

        def connect() -> None:
            source.targets = b"device-2\n"

        await self.poll(source, store, [connect])
        self.assertEqual(source.phone, "device-2")
        self.assertEqual(len(store.requests), 1)

    async def test_read_prompt_missing_and_multichunk(self) -> None:
        source = FakeSource()
        self.assertEqual(await source.read_prompt(), b"No request yet...\n")
        source.prompt = b"\r\n" + "世界".encode() * 25000 + b"\n"
        self.assertEqual(await source.read_prompt(), source.prompt)
        self.assertEqual(source.offsets.count(0), 2)
        self.assertEqual(source.offsets.count(65536), 2)
        self.assertEqual(source.offsets.count(131072), 2)
        self.assertEqual(source.calls.count(("list", "targets")), 1)
        source.prompt = b""
        self.assertEqual(await source.read_prompt(), b"")

    async def test_read_prompt_rejects_ambiguous_targets(self) -> None:
        source = FakeSource()
        source.targets = b"one\ntwo\n"
        with self.assertRaisesRegex(RuntimeError, "Multiple phones"):
            await source.read_prompt()

    async def test_explicit_target_never_discovers(self) -> None:
        source = FakeSource()
        source.phone = "explicit"
        store = RecordingStore()
        await self.poll(source, store, [])
        self.assertNotIn(("list", "targets"), source.calls)
        self.assertTrue(all(pin == "explicit" for pin in source.pins))

    def test_configuration(self) -> None:
        self.assertTrue(PHONE_DIR.endswith("/files/vera"))
        for interval in (0.0, -1.0, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                PhoneSource("hdc", poll_interval=interval)
        for phone in ("", "bad\nphone"):
            with self.assertRaises(ValueError):
                PhoneSource("hdc", phone=phone)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_bytes_and_suppressed_stderr(self) -> None:
        source = PhoneSource(sys.executable)
        raw = await source.command(
            "-c", "import os; os.write(1, b'\\xff\\r\\n'); os.write(2, b'secret')"
        )
        self.assertEqual(raw, b"\xff\r\n")

    async def test_failed_command_does_not_leak_output(self) -> None:
        source = PhoneSource(sys.executable)
        with self.assertRaisesRegex(RuntimeError, r"^hdc command failed \(exit status 7\)$"):
            await source.command("-c", "import sys; print('secret'); sys.exit(7)")
        with self.assertRaisesRegex(RuntimeError, "64 KiB"):
            await source.command("-c", "import os; os.write(1, b'x' * 65537)")
        self.assertEqual(
            len(await source.command("-c", "import os; os.write(1, b'x' * 65536)")),
            65536,
        )

    async def test_missing_executable_is_sanitized(self) -> None:
        source = PhoneSource("/nonexistent/private-secret/hdc")
        with self.assertRaisesRegex(RuntimeError, "^hdc executable not found;") as raised:
            await source.command("list", "targets")
        self.assertNotIn("private-secret", str(raised.exception))

    async def test_cancel_and_timeout_reap_process(self) -> None:
        create = asyncio.create_subprocess_exec
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                started = asyncio.Event()
                processes: list[asyncio.subprocess.Process] = []

                async def spawn(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
                    process = await create(*args, **kwargs)
                    processes.append(process)
                    started.set()
                    return process

                with (
                    patch("local_live_source.asyncio.create_subprocess_exec", spawn),
                    patch("local_live_source._COMMAND_TIMEOUT", 0.1 if timeout else 8.0),
                ):
                    task = asyncio.create_task(
                        PhoneSource(sys.executable).command("-c", "import time; time.sleep(60)")
                    )
                    await started.wait()
                    if timeout:
                        with self.assertRaisesRegex(RuntimeError, "timed out"):
                            await task
                    else:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                self.assertEqual(len(processes), 1)
                self.assertIsNotNone(processes[0].returncode)

    async def test_cancel_during_launch_reaps_process(self) -> None:
        create = asyncio.create_subprocess_exec
        started = asyncio.Event()
        release = asyncio.Event()
        processes: list[asyncio.subprocess.Process] = []

        async def spawn(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
            started.set()
            await release.wait()
            process = await create(*args, **kwargs)
            processes.append(process)
            return process

        with patch("local_live_source.asyncio.create_subprocess_exec", spawn):
            task = asyncio.create_task(
                PhoneSource(sys.executable).command("-c", "import time; time.sleep(60)")
            )
            await started.wait()
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2.0)
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].returncode)

    async def test_large_output_failure_reaps_without_deadlock(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "64 KiB"):
            await asyncio.wait_for(
                PhoneSource(sys.executable).command(
                    "-c", "import os; os.write(1, b'x' * 4000000)"
                ),
                2.0,
            )

    async def test_descendant_inheriting_stdout_is_killed(self) -> None:
        create = asyncio.create_subprocess_exec
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                read_fd, write_fd = os.pipe()
                started = asyncio.Event()
                processes: list[asyncio.subprocess.Process] = []

                async def spawn(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
                    self.assertTrue(kwargs["start_new_session"])
                    process = await create(*args, pass_fds=(write_fd,), **kwargs)
                    processes.append(process)
                    started.set()
                    return process

                script = (
                    "import os, subprocess, sys; "
                    "subprocess.Popen([sys.executable, '-c', "
                    "'import time; time.sleep(60)'], pass_fds=(int(sys.argv[1]),)); "
                    "os.write(int(sys.argv[1]), b'ready'); os._exit(0)"
                )
                try:
                    with (
                        patch("local_live_source.asyncio.create_subprocess_exec", spawn),
                        patch("local_live_source._COMMAND_TIMEOUT", 0.3 if timeout else 8.0),
                    ):
                        task = asyncio.create_task(
                            PhoneSource(sys.executable).command("-c", script, str(write_fd))
                        )
                        await started.wait()
                        os.close(write_fd)
                        write_fd = -1
                        ready: tuple[list[int], list[int], list[int]] = await asyncio.to_thread(
                            select.select, [read_fd], [], [], 2.0
                        )
                        self.assertTrue(ready[0])
                        self.assertEqual(os.read(read_fd, 5), b"ready")
                        if timeout:
                            with self.assertRaisesRegex(RuntimeError, "timed out"):
                                await asyncio.wait_for(task, 3.0)
                        else:
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(task, 3.0)
                    closed: tuple[list[int], list[int], list[int]] = await asyncio.to_thread(
                        select.select, [read_fd], [], [], 2.0
                    )
                    self.assertTrue(closed[0])
                    self.assertEqual(os.read(read_fd, 1), b"")
                    self.assertIsNotNone(processes[0].returncode)
                finally:
                    os.close(read_fd)
                    if write_fd >= 0:
                        os.close(write_fd)

    async def test_launch_cleanup_is_bounded_and_reaps_late_launch(self) -> None:
        create = asyncio.create_subprocess_exec
        started = asyncio.Event()
        release = asyncio.Event()
        processes: list[asyncio.subprocess.Process] = []

        async def spawn(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
            started.set()
            await release.wait()
            process = await create(*args, **kwargs)
            processes.append(process)
            return process

        with (
            patch("local_live_source.asyncio.create_subprocess_exec", spawn),
            patch("local_live_source._CLEANUP_TIMEOUT", 0.05),
        ):
            task = asyncio.create_task(
                PhoneSource(sys.executable).command("-c", "import time; time.sleep(60)")
            )
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 0.5)
            release.set()
            for _ in range(100):
                if processes and processes[0].returncode is not None:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(processes), 1)
            self.assertIsNotNone(processes[0].returncode)

    async def test_selected_target_is_passed_without_shell(self) -> None:
        create = asyncio.create_subprocess_exec
        received: list[tuple[str, ...]] = []

        async def spawn(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
            received.append(args)
            return await create(sys.executable, "-c", "pass", **kwargs)

        with patch("local_live_source.asyncio.create_subprocess_exec", spawn):
            await PhoneSource("hdc", phone="target;$x").command("shell", "stat")
        self.assertEqual(received, [("hdc", "-t", "target;$x", "shell", "stat")])


if __name__ == "__main__":
    unittest.main()
