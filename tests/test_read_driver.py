#!/usr/bin/env python3
"""Read driver tests: bounded, read-only access to durable session logs."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.read_driver import (  # noqa: E402
    ReadError, compact_event, read_session_log,
)
from function_bridge.server import Bridge  # noqa: E402

try:
    import zstandard as _zstd
except ImportError:
    _zstd = None

SID = "session-11111111-1111-1111-1111-111111111111"


def event(seq: int, kind: str, text: str | None = None) -> dict:
    row = {"type": kind, "seq": seq, "time": 1700000000000 + seq, "data": {}}
    if text is not None:
        if kind == "user/message":
            row["data"] = {"content": [{"type": "text", "text": text}], "role": "user"}
        elif kind == "assistant/message":
            row["data"] = {"message": {"role": "assistant",
                                       "content": [{"type": "text", "text": text},
                                                   {"type": "reasoning", "text": "hidden"}]}}
    return row


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                    encoding="utf-8")


def write_zstd_frames(path: Path, rows: list[dict]) -> None:
    compressor = _zstd.ZstdCompressor()
    path.write_bytes(b"".join(compressor.compress(
        (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")) for row in rows))


class ReadDriverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dsh_home = self.root / "dsh"
        self.session = self.dsh_home / "sessions" / "work--path" / SID
        self.session.mkdir(parents=True)
        self.log = self.session / "session.v4.jsonl.zstd"
        self.rows = [event(0, "session"), event(1, "turn/start"),
                     event(2, "user/message", "hello"),
                     event(3, "assistant/message", "world"),
                     event(4, "tool/call"), event(5, "user/message", "again")]
        write_jsonl(self.log, self.rows)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_messages_scope_extracts_text_and_hides_reasoning(self) -> None:
        result = read_session_log(self.dsh_home, SID)
        self.assertEqual(result["returned"], 3)
        self.assertEqual(result["matchedEvents"], 3)
        self.assertEqual(result["totalEvents"], 6)
        self.assertEqual(result["location"], "active")
        self.assertEqual(result["encoding"], "jsonl")
        texts = [row.get("text") for row in result["events"]]
        self.assertEqual(texts, ["hello", "world", "again"])
        self.assertNotIn("hidden", json.dumps(result))

    def test_include_reasoning(self) -> None:
        result = read_session_log(self.dsh_home, SID, include_reasoning=True)
        self.assertIn("hidden", result["events"][1]["text"])

    def test_limit_offset_and_has_more(self) -> None:
        first = read_session_log(self.dsh_home, SID, limit=2)
        self.assertEqual(first["returned"], 2)
        self.assertTrue(first["hasMore"])
        self.assertEqual(first["truncatedBy"], "limit")
        second = read_session_log(self.dsh_home, SID, limit=2, offset=2)
        self.assertEqual([r["seq"] for r in second["events"]], [5])
        self.assertFalse(second["hasMore"])

    def test_tail_option_matches_explicit_offset(self) -> None:
        tail = read_session_log(self.dsh_home, SID, limit=2, tail=True)
        explicit = read_session_log(self.dsh_home, SID, limit=2, offset=1)
        self.assertEqual([r["text"] for r in tail["events"]], ["world", "again"])
        self.assertEqual(tail["events"], explicit["events"])
        self.assertEqual(tail["offset"], 1)
        self.assertFalse(tail["hasMore"])
        self.assertIsNone(tail["truncatedBy"])

    def test_max_bytes_truncation(self) -> None:
        result = read_session_log(self.dsh_home, SID, max_bytes=120)
        self.assertEqual(result["truncatedBy"], "maxBytes")
        self.assertTrue(result["hasMore"])
        self.assertLessEqual(result["returnedBytes"], 120)

    def test_types_override_and_events_scope(self) -> None:
        result = read_session_log(self.dsh_home, SID, scope="events",
                                  types=["tool/call"], limit=10)
        self.assertEqual(result["returned"], 1)
        self.assertEqual(result["events"][0]["type"], "tool/call")
        all_events = read_session_log(self.dsh_home, SID, scope="events", limit=10)
        self.assertEqual(all_events["returned"], 6)

    def test_summary_has_histogram_and_no_events(self) -> None:
        result = read_session_log(self.dsh_home, SID, scope="summary")
        self.assertEqual(result["events"], [])
        self.assertEqual(result["typeHistogram"]["user/message"], 2)
        self.assertEqual(result["turns"], 1)
        self.assertEqual(result["firstTime"], 1700000000000)

    def test_bad_lines_are_counted_not_fatal(self) -> None:
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write("{not json}\n")
        result = read_session_log(self.dsh_home, SID, scope="summary")
        self.assertEqual(result["badLines"], 1)
        self.assertEqual(result["totalEvents"], 6)

    def test_missing_log_error(self) -> None:
        self.log.unlink()
        with self.assertRaises(ReadError) as ctx:
            read_session_log(self.dsh_home, SID)
        self.assertEqual(ctx.exception.code, "no_session_log")
        self.assertIn("includeTrash", ctx.exception.message)

    def test_bad_scope_error(self) -> None:
        with self.assertRaises(ReadError) as ctx:
            read_session_log(self.dsh_home, SID, scope="everything")
        self.assertEqual(ctx.exception.code, "bad_request")

    @unittest.skipUnless(_zstd, "zstandard not installed")
    def test_zstd_multi_frame_stream(self) -> None:
        write_zstd_frames(self.log, self.rows)
        result = read_session_log(self.dsh_home, SID)
        self.assertEqual(result["encoding"], "zstd-frames")
        # A single decompress() would only see the first (session) frame.
        self.assertEqual(result["totalEvents"], 6)
        self.assertEqual(result["returned"], 3)
        # One frame per event: a plain decompress() sees only the first frame.
        first_frame = _zstd.ZstdDecompressor().decompress(
            self.log.read_bytes(), max_output_size=8 * 1024 * 1024)
        self.assertEqual(len(first_frame.decode("utf-8").strip().splitlines()), 1)

    @unittest.skipUnless(_zstd, "zstandard not installed")
    def test_frame_index_tail_read_and_cache_invalidation(self) -> None:
        rows = [event(index, "user/message", f"secret-{index}") for index in range(40)]
        write_zstd_frames(self.log, rows)
        cache_dir = self.root / "frame-cache"
        summary = read_session_log(self.dsh_home, SID, scope="summary", cache_dir=cache_dir)
        self.assertEqual(summary["totalEvents"], 40)
        self.assertEqual(summary["frameIndex"]["decompressed"], 0)
        self.assertFalse(summary["frameIndex"]["cached"])
        cache_files = list(cache_dir.glob("*.json"))
        self.assertEqual(len(cache_files), 1)
        self.assertNotIn("secret", cache_files[0].read_text(encoding="utf-8"))
        tail = read_session_log(self.dsh_home, SID, limit=2, offset=38, cache_dir=cache_dir)
        self.assertEqual([row["text"] for row in tail["events"]], ["secret-38", "secret-39"])
        self.assertTrue(tail["frameIndex"]["cached"])
        self.assertLess(tail["frameIndex"]["decompressed"], 40)
        self.assertLessEqual(tail["frameIndex"]["decompressed"], 3)
        tail_snapshot = read_session_log(self.dsh_home, SID, limit=2, tail=True,
                                         cache_dir=cache_dir)
        self.assertEqual([row["text"] for row in tail_snapshot["events"]],
                         ["secret-38", "secret-39"])
        self.assertEqual(tail_snapshot["offset"], 38)
        self.assertFalse(tail_snapshot["hasMore"])
        summary_again = read_session_log(self.dsh_home, SID, scope="summary",
                                         cache_dir=cache_dir)
        self.assertTrue(summary_again["frameIndex"]["cached"])
        rows.append(event(40, "user/message", "secret-40"))
        write_zstd_frames(self.log, rows)
        summary_new = read_session_log(self.dsh_home, SID, scope="summary",
                                       cache_dir=cache_dir)
        self.assertEqual(summary_new["totalEvents"], 41)
        self.assertFalse(summary_new["frameIndex"]["cached"])

    @unittest.skipUnless(_zstd, "zstandard not installed")
    def test_frame_index_handles_line_split_across_frames(self) -> None:
        line = (json.dumps(event(0, "user/message", "跨帧文本"), ensure_ascii=False)
                + "\n").encode("utf-8")
        compressor = _zstd.ZstdCompressor()
        self.log.write_bytes(compressor.compress(line[:12]) + compressor.compress(line[12:]))
        result = read_session_log(self.dsh_home, SID, cache_dir=self.root / "frame-cache")
        self.assertEqual(result["returned"], 1)
        self.assertEqual(result["events"][0]["text"], "跨帧文本")

    def test_trash_session_is_readable_via_bridge(self) -> None:
        self.log.unlink()
        trash = self.dsh_home / "trash" / f"{SID}-20261213-134934"
        buried = trash / "work--path" / SID
        buried.mkdir(parents=True)
        write_jsonl(buried / "session.v4.jsonl.zstd", self.rows)
        (trash / "manifest.json").write_text("{}", encoding="utf-8")
        bridge = Bridge(self.root / "bridge", self.dsh_home, "token")
        self.assertEqual(bridge.sessions(), [])
        request = {
            "version": 1, "id": "req-read-trash", "ts": "now",
            "from": {"agent": "workbuddy"}, "auth": {"token": "token"},
            "target": {"kind": "session", "sessionId": SID},
            "action": {"type": "read", "includeTrash": True, "limit": 10},
            "policy": {"idempotencyKey": "req-read-trash"},
        }
        self.assertIsNone(bridge.validate(request))
        status, result = bridge.process(request)
        self.assertEqual(status, "done")
        self.assertEqual(result["location"], "trash")
        self.assertEqual(result["returned"], 3)
        without = dict(request, action={"type": "read"})
        self.assertEqual(bridge.process(without)[1]["error"], "not_found")

    def test_bridge_read_happy_path(self) -> None:
        bridge = Bridge(self.root / "bridge", self.dsh_home, "token")
        request = {
            "version": 1, "id": "req-read", "ts": "now",
            "from": {"agent": "workbuddy"}, "auth": {"token": "token"},
            "target": {"kind": "session", "sessionId": SID},
            "action": {"type": "read", "scope": "messages", "limit": 2},
            "policy": {"idempotencyKey": "req-read"},
        }
        self.assertIsNone(bridge.validate(request))
        status, result = bridge.process(request)
        self.assertEqual(status, "done")
        self.assertEqual(result["returned"], 2)
        audit = (self.root / "bridge" / "audit.jsonl").read_text(encoding="utf-8")
        self.assertIn('"read"', audit)
        self.assertNotIn("hello", audit)  # event text never goes to the journal


class CompactEventSourceKindTests(unittest.TestCase):
    def test_runtime_context_source_kind_is_preserved(self):
        row = compact_event({
            "type": "user/message", "seq": 7, "time": 123,
            "data": {"role": "user",
                     "content": [{"type": "text", "text": "Current runtime context..."}],
                     "source": {"kind": "runtime-context", "form": "snapshot"}},
        })
        self.assertEqual(row["sourceKind"], "runtime-context")
        self.assertEqual(row["role"], "user")
        self.assertIn("Current runtime context", row["text"])


if __name__ == "__main__":
    unittest.main()
