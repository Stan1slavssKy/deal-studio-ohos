from __future__ import annotations

import dataclasses
import unittest
from unittest.mock import patch

from local_live import MAX_FIELD_CHARS, MAX_MARKER_CHARS, TRUNCATION_MARKER, LiveStore, Request, sanitize


LOCAL_HEADER = "======== request 12 · screen · repair · 12:34:56 · prompt 1234 chars · up to 800 tokens\n"
CLOUD_HEADER = "======== cloud 3 · plan (provider/model-v2, cloud) · first · 12:35:00\n"
LOCAL_SUMMARY = "stop, 400 tokens in (300 kept, prefill 125 ms), 20 out (500 ms, 40.0 tok/s)"
CLOUD_SUMMARY = "tool_calls, 800 tokens in (640 cached), 50 out, 1500 ms"
LOCAL = (
    "\n" + LOCAL_HEADER
    + "--- system: You write 世界.\nContinue the system prompt.\n"
    + "--- user: Fix café 🦊\nKeep both lines.\n"
    + "--- problem:\nCompiler: expected number\nCheck: wrong output\n"
    + "--- reply:\nHere is 修正 🦊\nA second line.\n--- end: " + LOCAL_SUMMARY + "\n"
)
CLOUD = (
    CLOUD_HEADER
    + "--- system: Plan neutrally.\n--- user: My trip\n--- reply:\nA plan 🌍\n--- end: "
    + CLOUD_SUMMARY + "\n"
)


def feed_bytes(store: LiveStore, text: str) -> None:
    for byte in text.encode("utf-8"):
        store.feed(bytes((byte,)))


class LiveModelTests(unittest.TestCase):
    def assert_fixture(self, store: LiveStore) -> None:
        self.assertEqual(len(store.requests), 2)
        local, cloud = store.requests
        self.assertEqual(local.sequence, 1)
        self.assertEqual(local.request_id, "request 12")
        self.assertEqual(local.kind, "screen")
        self.assertEqual(local.turn, "repair")
        self.assertEqual(local.source, "local")
        self.assertIsNone(local.model)
        self.assertEqual(local.time_label, "12:34:56")
        self.assertEqual(local.prompt_chars, 1234)
        self.assertEqual(local.token_limit, 800)
        self.assertEqual(
            local.prompt,
            "system: You write 世界.\nContinue the system prompt.\nuser: Fix café 🦊\nKeep both lines.\n",
        )
        self.assertEqual(local.problem, "Compiler: expected number\nCheck: wrong output\n")
        self.assertEqual(local.reply, "Here is 修正 🦊\nA second line.\n")
        self.assertEqual(local.finish, "stop")
        self.assertEqual(local.status, "done")
        self.assertEqual(local.summary, LOCAL_SUMMARY)
        self.assertEqual(local.input_tokens, 400)
        self.assertEqual(local.cached_tokens, 300)
        self.assertEqual(local.cache_kind, "kept")
        self.assertEqual(local.output_tokens, 20)
        self.assertEqual(local.prefill_ms, 125.0)
        self.assertEqual(local.decode_ms, 500.0)
        self.assertEqual(local.elapsed_ms, 625.0)
        self.assertEqual(local.tokens_per_second, 40.0)
        self.assertIsNotNone(local.first_output_at)
        self.assertIsNotNone(local.ended_at)
        self.assertEqual(cloud.sequence, 2)
        self.assertEqual(cloud.request_id, "cloud 3")
        self.assertEqual(cloud.kind, "plan")
        self.assertEqual(cloud.turn, "first")
        self.assertEqual(cloud.source, "cloud")
        self.assertEqual(cloud.model, "provider/model-v2")
        self.assertEqual(cloud.time_label, "12:35:00")
        self.assertIsNone(cloud.prompt_chars)
        self.assertIsNone(cloud.token_limit)
        self.assertEqual(cloud.prompt, "system: Plan neutrally.\nuser: My trip\n")
        self.assertEqual(cloud.problem, "")
        self.assertEqual(cloud.reply, "A plan 🌍\n")
        self.assertEqual(cloud.finish, "tool_calls")
        self.assertEqual(cloud.status, "done")
        self.assertEqual(cloud.summary, CLOUD_SUMMARY)
        self.assertEqual(cloud.input_tokens, 800)
        self.assertEqual(cloud.cached_tokens, 640)
        self.assertEqual(cloud.cache_kind, "cached")
        self.assertEqual(cloud.output_tokens, 50)
        self.assertEqual(cloud.elapsed_ms, 1500.0)
        self.assertIsNone(cloud.prefill_ms)
        self.assertIsNone(cloud.decode_ms)
        self.assertIsNone(cloud.tokens_per_second)
        self.assertIs(store.current, cloud)

    def test_fixture_one_byte_at_a_time(self) -> None:
        store = LiveStore()
        feed_bytes(store, LOCAL + CLOUD)
        store.end_stream()
        self.assert_fixture(store)

    def test_fixture_at_every_byte_boundary(self) -> None:
        payload = (LOCAL + CLOUD).encode("utf-8")
        for boundary in range(len(payload) + 1):
            with self.subTest(boundary=boundary):
                store = LiveStore()
                store.feed(payload[:boundary])
                store.feed(payload[boundary:])
                store.end_stream()
                self.assert_fixture(store)

    def test_incomplete_reply_is_immediate_and_not_duplicated(self) -> None:
        store = LiveStore()
        store.feed((LOCAL_HEADER + "--- reply:\n").encode())
        request = store.requests[0]
        self.assertEqual(request.status, "waiting")
        with patch("local_live.time.monotonic", return_value=20.0):
            store.feed(b"hel")
        self.assertEqual(request.reply, "hel")
        self.assertEqual(request.status, "writing")
        self.assertEqual(request.first_output_at, 20.0)
        store.feed(b"lo")
        self.assertEqual(request.reply, "hello")
        store.feed(b"\n--- en")
        self.assertEqual(request.reply, "hello\n")
        self.assertIsNone(request.finish)
        store.feed(b"d: stop, nothing else\n")
        self.assertEqual(request.reply, "hello\n")
        self.assertEqual(request.status, "done")
        self.assertEqual(request.first_output_at, 20.0)

    def test_possible_markers_are_held_then_disambiguated(self) -> None:
        store = LiveStore()
        store.feed((LOCAL_HEADER + "--- reply:\n").encode())
        request = store.requests[0]
        store.feed(b"--- re")
        self.assertEqual(request.reply, "")
        store.feed(b"ally just text")
        self.assertEqual(request.reply, "--- really just text")
        store.feed(b"\n======== cloud ")
        self.assertEqual(request.reply, "--- really just text\n")
        store.feed(b"not a number")
        self.assertEqual(request.reply, "--- really just text\n======== cloud not a number")
        store.end_stream()
        self.assertEqual(request.status, "interrupted")

    def test_malformed_headers_are_reply_content(self) -> None:
        malformed = (
            "======== content\n======== request nope · kind · first · 00:00:00\n"
            "======== request 3 not a header\n======== request 9 · incomplete\n"
            "======== cloud 2\n--- problem: not a marker\n--- reply: neither\n"
            "(the file started again) not really\n======== request 2 · · first · 00:00:00\n"
        )
        store = LiveStore()
        feed_bytes(store, LOCAL_HEADER + "--- reply:\n" + malformed)
        self.assertEqual(len(store.requests), 1)
        self.assertEqual(store.requests[0].reply, malformed)
        store.end_stream()

    def test_new_header_interrupts_and_wire_id_is_not_sequence(self) -> None:
        store = LiveStore()
        with patch("local_live.time.monotonic", return_value=10.0):
            store.feed((LOCAL_HEADER + "--- reply:\nunfinished").encode())
        previous = store.requests[0]
        with patch("local_live.time.monotonic", return_value=11.0):
            feed_bytes(store, "\n" + LOCAL_HEADER)
        self.assertEqual(previous.status, "interrupted")
        self.assertEqual(previous.reply, "unfinished\n")
        self.assertEqual(previous.observed_at, 10.0)
        self.assertEqual(previous.ended_at, 11.0)
        self.assertEqual(store.requests[1].observed_at, 11.0)
        self.assertEqual([request.sequence for request in store.requests], [1, 2])
        self.assertEqual(store.requests[1].request_id, previous.request_id)
        self.assertEqual(store.requests[1].status, "waiting")

    def test_restart_discards_parser_state_not_history(self) -> None:
        store = LiveStore()
        store.feed((LOCAL_HEADER + "--- reply:\ntext\n--- en").encode())
        store.feed(b"\xf0\x9f")
        previous = store.requests[0]
        revision = store.revision
        store.restart()
        self.assertGreater(store.revision, revision)
        self.assertEqual(previous.status, "interrupted")
        self.assertEqual(previous.reply, "text\n")
        store.feed(CLOUD.encode())
        self.assertEqual(len(store.requests), 2)
        self.assertEqual(store.requests[1].reply, "A plan 🌍\n")
        self.assertIs(store.requests[0], previous)

    def test_old_restart_sentinel(self) -> None:
        store = LiveStore()
        feed_bytes(store, LOCAL_HEADER + "--- reply:\nstopped\n(the file started again)\nnoise\n" + CLOUD)
        self.assertEqual(len(store.requests), 2)
        self.assertEqual(store.requests[0].finish, "interrupted")
        self.assertEqual(store.requests[0].reply, "stopped\n")
        self.assertEqual(store.requests[1].finish, "tool_calls")

    def test_eof_flushes_unterminated_content_and_decoder(self) -> None:
        store = LiveStore()
        store.feed((LOCAL_HEADER + "--- reply:\nabc").encode() + b"\xf0\x9f")
        self.assertEqual(store.requests[0].reply, "abc")
        store.end_stream()
        self.assertEqual(store.requests[0].reply, "abc�")
        self.assertEqual(store.requests[0].status, "interrupted")
        revision = store.revision
        store.end_stream()
        self.assertEqual(store.revision, revision)
        store.feed(CLOUD.encode())
        self.assertEqual(len(store.requests), 2)

    def test_eof_flushes_marker_and_potential_prefix(self) -> None:
        for final in ("--- end: length, more details", "--- end: stop, more details"):
            with self.subTest(final=final):
                store = LiveStore()
                feed_bytes(store, LOCAL_HEADER + "--- reply:\nreply\n" + final)
                store.end_stream()
                self.assertEqual(store.requests[0].summary, final[len("--- end: "):])
                self.assertEqual(store.requests[0].reply, "reply\n")
                self.assertIsNotNone(store.requests[0].ended_at)
        store = LiveStore()
        feed_bytes(store, LOCAL_HEADER + "--- reply:\n--- en")
        store.end_stream()
        self.assertEqual(store.requests[0].reply, "--- en")
        store = LiveStore()
        store.feed(LOCAL_HEADER.rstrip("\n").encode())
        self.assertEqual(store.requests, [])
        store.end_stream()
        self.assertEqual(store.requests[0].status, "interrupted")

    def test_multiline_prompt_and_problem_at_eof(self) -> None:
        store = LiveStore()
        feed_bytes(
            store,
            LOCAL_HEADER + "--- system: System\nMore system\n--- assistant: Earlier\n"
            + "--- tool: Tool result\n--- user: User\nMore user\n--- problem:\nError one\nError two",
        )
        store.end_stream()
        request = store.requests[0]
        self.assertEqual(
            request.prompt,
            "system: System\nMore system\nassistant: Earlier\ntool: Tool result\nuser: User\nMore user\n",
        )
        self.assertEqual(request.problem, "Error one\nError two")
        self.assertEqual(request.reply, "")
        self.assertIsNone(request.first_output_at)

    def test_unknown_metrics_and_finish_are_preserved(self) -> None:
        summary = "provider_specific_reason, unknown tokens in (unknown cached), ? out, mystery time, details 🦊"
        store = LiveStore()
        feed_bytes(store, CLOUD_HEADER + "--- reply:\nanswer\n--- end: " + summary + "\n")
        request = store.requests[0]
        self.assertEqual(request.summary, summary)
        self.assertEqual(request.finish, "provider_specific_reason")
        self.assertEqual(request.status, "unknown")
        for name in (
            "input_tokens", "cached_tokens", "cache_kind", "output_tokens", "prefill_ms",
            "decode_ms", "elapsed_ms", "tokens_per_second",
        ):
            self.assertIsNone(getattr(request, name))

    def test_statuses(self) -> None:
        for finish, status in (
            ("stop", "done"), ("tool_calls", "done"), ("end_turn", "done"), ("length", "limit"),
            ("cancelled", "cancelled"), ("error", "error"), ("interrupted", "interrupted"),
            ("provider_specific_reason", "unknown"), ("content_filter", "blocked"),
        ):
            with self.subTest(finish=finish):
                store = LiveStore()
                feed_bytes(store, LOCAL_HEADER + "--- reply:\n--- end: " + finish + ", details\n")
                self.assertEqual(store.requests[0].status, status)
        request = Request(sequence=1)
        self.assertEqual(request.status, "waiting")
        request.reply = "hello"
        self.assertEqual(request.status, "writing")
        request.finish = "stop"
        self.assertEqual(request.status, "done")
        self.assertTrue(dataclasses.is_dataclass(request))

    def test_content_filter_is_blocked_and_preserves_summary(self) -> None:
        summary = "content_filter, 800 tokens in (640 cached), 0 out, 1500 ms"
        store = LiveStore()
        feed_bytes(store, CLOUD_HEADER + "--- reply:\n--- end: " + summary + "\n")
        request = store.requests[0]
        self.assertEqual(request.finish, "content_filter")
        self.assertEqual(request.status, "blocked")
        self.assertEqual(request.summary, summary)
        self.assertIsNotNone(request.ended_at)

    def test_ended_request_without_finish_is_unknown(self) -> None:
        request = Request(sequence=1, ended_at=1.0)
        self.assertEqual(request.status, "unknown")

    def test_long_streaming_line_is_bounded_and_not_pending(self) -> None:
        store = LiveStore()
        store.feed((LOCAL_HEADER + "--- reply:\n").encode())
        request = store.requests[0]
        for _ in range(4096):
            store.feed(b"x" * 256)
            self.assertEqual(store._pending.tell(), 0)
        self.assertLessEqual(len(request.reply), MAX_FIELD_CHARS)
        self.assertTrue(request.reply.endswith(TRUNCATION_MARKER))
        self.assertEqual(request.reply.count(TRUNCATION_MARKER), 1)
        self.assertEqual(set(request.reply.removesuffix(TRUNCATION_MARKER)), {"x"})
        store.feed(b"\n--- end: stop, details\n")
        self.assertEqual(request.finish, "stop")
        self.assertEqual(request.summary, "stop, details")

    def test_long_one_byte_line_without_reassembly(self) -> None:
        store = LiveStore()
        store.feed((LOCAL_HEADER + "--- reply:\n").encode())
        for _ in range(30000):
            store.feed(b"z")
        self.assertEqual(store.requests[0].reply, "z" * 30000)
        store.feed(b"\n--- end: stop, details\n")
        self.assertEqual(store.requests[0].reply, "z" * 30000 + "\n")

    def test_all_body_fields_are_capped(self) -> None:
        store = LiveStore()
        store.feed(LOCAL_HEADER.encode())
        for marker in ("--- system: ", "--- problem:\n", "--- reply:\n"):
            store.feed(marker.encode())
            store.feed(b"a" * (MAX_FIELD_CHARS * 2))
            store.feed(b"\n")
        request = store.requests[0]
        for name in ("prompt", "problem", "reply"):
            value = str(getattr(request, name))
            self.assertLessEqual(len(value), MAX_FIELD_CHARS)
            self.assertTrue(value.endswith(TRUNCATION_MARKER))
            self.assertEqual(value.count(TRUNCATION_MARKER), 1)

    def test_unbounded_marker_candidates_are_capped(self) -> None:
        store = LiveStore()
        store.feed((LOCAL_HEADER + "--- reply:\n--- end: ").encode())
        for _ in range(100):
            store.feed(b"a" * 1000)
            self.assertLessEqual(store._pending.tell(), MAX_MARKER_CHARS)
        store.end_stream()
        self.assertLessEqual(len(store.requests[0].summary), MAX_MARKER_CHARS + len(TRUNCATION_MARKER))
        self.assertTrue(store.requests[0].summary.endswith(TRUNCATION_MARKER))

    def test_huge_numeric_metrics_are_unknown_not_partial(self) -> None:
        huge = "9" * 2000
        summary = f"error, {huge} tokens in ({huge} kept, prefill {huge} ms), {huge} out ({huge} ms, {huge} tok/s)"
        store = LiveStore()
        store.feed((LOCAL_HEADER + "--- reply:\n--- end: " + summary + "\n").encode())
        request = store.requests[0]
        self.assertEqual(request.finish, "error")
        self.assertEqual(request.summary, summary)
        self.assertIsNone(request.input_tokens)
        self.assertIsNone(request.cached_tokens)
        self.assertIsNone(request.output_tokens)
        self.assertIsNone(request.prefill_ms)
        self.assertIsNone(request.decode_ms)
        self.assertIsNone(request.tokens_per_second)

    def test_dataclass_text_fields_remain_strings_and_assignable(self) -> None:
        store = LiveStore()
        store.feed(LOCAL.encode())
        request = store.requests[0]
        snapshot = dataclasses.asdict(request)
        self.assertEqual(snapshot["reply"], request.reply)
        self.assertEqual(snapshot["prompt"], request.prompt)
        self.assertEqual(snapshot["problem"], request.problem)
        request.reply = "replacement"
        self.assertEqual(request.reply, "replacement")
        copied = dataclasses.replace(request, sequence=2)
        self.assertEqual(copied.reply, "replacement")
        self.assertEqual(copied.prompt, request.prompt)

    def test_sanitize_terminal_sequences_and_controls(self) -> None:
        cases = (
            ("plain café 🦊\n\ttab", "plain café 🦊\n\ttab"),
            ("a\x1b[31mred\x1b[0mz", "aredz"),
            ("a\x1b]0;window title\x07z", "az"),
            ("a\x1b]8;;https://example.invalid\x1b\\link\x1b]8;;\x1b\\z", "alinkz"),
            ("a\x1bPpayload\x1b\\z", "az"),
            ("a\x1b^payload\x1b\\z", "az"),
            ("a\x1b_payload\x1b\\z", "az"),
            ("a\x9b31mred\x9b0mz", "aredz"),
            ("a\x9dtitle\x9cz", "az"),
            ("a\x00\r\b\x07\x7f\x85z", "az"),
            ("a\x1b[31", "a"),
            ("a\x1b]unfinished", "a"),
            ("a\x1b", "a"),
            ("a\x1b(Bz", "az"),
        )
        for text, expected in cases:
            with self.subTest(text=repr(text)):
                self.assertEqual(sanitize(text), expected)
        store = LiveStore()
        feed_bytes(store, LOCAL_HEADER + "--- reply:\n\x1b[31munsafe\x1b[0m")
        self.assertEqual(sanitize(store.requests[0].reply), "unsafe")

    def test_headers_and_connection_are_sanitized(self) -> None:
        store = LiveStore()
        feed_bytes(store, LOCAL_HEADER.replace("screen", "\x1b[31mscreen\x1b[0m"))
        self.assertEqual(store.requests[0].kind, "screen")
        feed_bytes(store, CLOUD_HEADER.replace("provider/model-v2", "\x1b]0;title\x07provider/model-v2"))
        self.assertEqual(store.requests[1].model, "provider/model-v2")
        self.assertEqual(store.connection, "Waiting for source")
        revision = store.revision
        store.set_connection("\x1b[32mConnected\x1b[0m\r")
        self.assertEqual(store.connection, "Connected")
        self.assertGreater(store.revision, revision)
        revision = store.revision
        store.set_connection("Connected")
        self.assertEqual(store.revision, revision)

    def test_history_eviction_and_unique_sequences(self) -> None:
        store = LiveStore(max_requests=2)
        for _ in range(5):
            store.feed(LOCAL.encode())
        self.assertEqual([request.sequence for request in store.requests], [4, 5])
        self.assertEqual([request.request_id for request in store.requests], ["request 12"] * 2)
        store.restart()
        store.feed(CLOUD.encode())
        self.assertEqual([request.sequence for request in store.requests], [5, 6])
        self.assertIs(store.current, store.requests[-1])
        with self.assertRaises(ValueError):
            LiveStore(max_requests=0)
        default = LiveStore()
        for _ in range(205):
            default.feed(LOCAL.encode())
        self.assertEqual(len(default.requests), 200)
        self.assertEqual(default.requests[0].sequence, 6)

    def test_empty_stream_and_unframed_content(self) -> None:
        store = LiveStore()
        store.feed(b"orphan reply\n--- end: stop\n")
        store.end_stream()
        self.assertEqual(store.requests, [])
        self.assertIsNone(store.current)
        self.assertEqual(store.revision, 0)

    def test_revision_tracks_reply_and_finish(self) -> None:
        store = LiveStore()
        self.assertEqual(store.revision, 0)
        store.feed(LOCAL_HEADER.encode())
        before = store.revision
        store.feed(b"--- reply:\na")
        self.assertGreater(store.revision, before)
        before = store.revision
        store.feed(b"b")
        self.assertGreater(store.revision, before)
        before = store.revision
        store.feed(b"\n--- end: stop\n")
        self.assertGreater(store.revision, before)


if __name__ == "__main__":
    unittest.main()
