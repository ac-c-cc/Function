"""Snapshot-bound read cursors for DSH and cross-agent reads."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.local_db import LocalDatabase, collect_events  # noqa: E402
from function_bridge.server import Bridge  # noqa: E402
from function_bridge.session_index import SessionIndex  # noqa: E402

UUID = "11111111-1111-1111-1111-111111111111"
DSH_SID = "session-22222222-2222-2222-2222-222222222222"


class CursorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.dsh_home = self.home / ".dsh"
        log_dir = self.dsh_home / "sessions" / "slug" / DSH_SID
        log_dir.mkdir(parents=True)
        self.dsh_log = log_dir / "session.v4.jsonl.zstd"
        self._write_dsh(5)
        source = self.home / ".workbuddy/projects/proj" / f"{UUID}.jsonl"
        source.parent.mkdir(parents=True)
        self.wb_source = source
        self._write_wb(5)
        self.index = SessionIndex(self.home / "root", self.home)
        self.db = LocalDatabase(self.home / "database", self.index)
        self.db.ensure_layout()
        self.db.ingest(reason="manual")
        self.bridge = Bridge(self.home / "bridge", self.dsh_home, "token",
                             session_index=self.index, allowed_agents=["workbuddy"],
                             local_db=self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def _write_dsh(self, count):
        rows = [{
            "type": "user/message", "seq": index, "time": 1700000000000 + index,
            "data": {"content": [{"type": "text", "text": f"dsh-{index}"}]},
        } for index in range(count)]
        self.dsh_log.write_text("".join(json.dumps(row) + "\n" for row in rows),
                                encoding="utf-8")

    def _write_wb(self, count):
        rows = [{
            "type": "message", "sessionId": UUID, "cwd": "E:\\p",
            "timestamp": 1700000000000 + index, "role": "user",
            "content": [{"type": "input_text", "text": f"wb-{index}"}],
        } for index in range(count)]
        self.wb_source.write_text("".join(json.dumps(row) + "\n" for row in rows),
                                  encoding="utf-8")

    def _dsh_read(self, action):
        req = {
            "id": "req", "ts": "now", "from": {"agent": "workbuddy"},
            "auth": {"token": "token"}, "agent": "dsh",
            "target": {"kind": "session", "sessionId": DSH_SID},
            "action": {"type": "read", "scope": "messages", **action},
            "policy": {"idempotencyKey": "k"},
        }
        return self.bridge.process(req)

    def _wb_read(self, action):
        req = {
            "id": "req", "ts": "now", "from": {"agent": "workbuddy"},
            "auth": {"token": "token"}, "agent": "workbuddy",
            "target": {"kind": "session", "sessionId": UUID},
            "action": {"type": "read", "scope": "messages", **action},
            "policy": {"idempotencyKey": "k"},
        }
        return self.bridge.process(req)

    def test_dsh_cursor_pages_and_detects_stale_snapshot(self):
        status, first = self._dsh_read({"limit": 2})
        self.assertEqual(status, "done")
        self.assertEqual([e["text"] for e in first["events"]], ["dsh-0", "dsh-1"])
        self.assertTrue(first["hasMore"])
        self.assertTrue(first["nextCursor"])
        self.assertTrue(first["snapshotId"])
        status, second = self._dsh_read({"limit": 2, "cursor": first["nextCursor"]})
        self.assertEqual([e["text"] for e in second["events"]], ["dsh-2", "dsh-3"])
        # Snapshot changed -> old cursor is rejected with a warning and restarts.
        self._write_dsh(6)
        status, stale = self._dsh_read({"limit": 2, "cursor": first["nextCursor"]})
        self.assertEqual(status, "done")
        self.assertIn("cursor_stale", stale["warnings"])
        self.assertEqual([e["text"] for e in stale["events"]], ["dsh-0", "dsh-1"])
        status, invalid = self._dsh_read({"limit": 2, "cursor": "not-a-cursor"})
        self.assertIn("invalid_cursor", invalid["warnings"])

    def test_cross_agent_cursor_head_and_tail(self):
        status, first = self._wb_read({"limit": 2, "order": "head"})
        self.assertEqual(status, "done")
        self.assertEqual([e["text"] for e in first["events"]], ["wb-0", "wb-1"])
        self.assertTrue(first["nextCursor"])
        self.assertTrue(first["cacheVersion"])
        status, second = self._wb_read({"limit": 2, "cursor": first["nextCursor"]})
        self.assertEqual([e["text"] for e in second["events"]], ["wb-2", "wb-3"])
        status, tail = self._wb_read({"limit": 2, "order": "tail"})
        self.assertEqual([e["text"] for e in tail["events"]], ["wb-3", "wb-4"])
        status, older = self._wb_read({"limit": 2, "cursor": tail["nextCursor"]})
        self.assertEqual([e["text"] for e in older["events"]], ["wb-1", "wb-2"])
        # Cache snapshot changes after a source update + access write.
        self._write_wb(6)
        self.index.refresh(agents=["workbuddy"])
        record = self.index.get("workbuddy", UUID)
        events, scanned, partial, truncated = collect_events(record)
        self.db.update_on_access("workbuddy", record, events, scanned=scanned,
                                 partial=partial, truncated=truncated)
        status, stale = self._wb_read({"limit": 2, "cursor": first["nextCursor"]})
        self.assertIn("cursor_stale", stale["warnings"])
        self.assertEqual([e["text"] for e in stale["events"]], ["wb-0", "wb-1"])


if __name__ == "__main__":
    unittest.main()
