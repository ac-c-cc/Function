"""Contract fixtures for the five local adapters and the two cloud snapshots.

Each fixture is a sanitized minimal sample of the on-disk / snapshot shape;
it guards against silent format drift (for example WorkBuddy switching from
``text`` to ``input_text`` content parts).
"""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.local_db import LocalDatabase, collect_dsh_events  # noqa: E402
from function_bridge.session_index import (  # noqa: E402
    SessionIndex, SessionRecord, enumerate_orca,
)

UUID = "11111111-1111-1111-1111-111111111111"
TRAE_CLOUD_ID = "a" * 24
WB_CLOUD_ID = "2127816849247547392"

try:
    import zstandard as _zstd
except ImportError:  # pragma: no cover
    _zstd = None


class AdapterContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.index = SessionIndex(self.home / "root", self.home)
        self.db = LocalDatabase(self.home / "database", self.index)
        self.db.ensure_layout()

    def tearDown(self):
        self.tmp.cleanup()

    def test_workbuddy_and_codebuddy_local_ndjson(self):
        for agent, part_type, needle in (
                ("workbuddy", "input_text", "workbuddy contract needle"),
                ("codebuddy", "output_text", "codebuddy contract needle")):
            path = self.home / f".{agent}/projects/proj/{UUID}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "type": "message", "sessionId": UUID, "cwd": "E:\\p",
                "timestamp": 1700000000000, "role": "user",
                "content": [{"type": part_type, "text": needle}],
            }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.index.refresh()
        for agent in ("workbuddy", "codebuddy"):
            record = self.index.get(agent, UUID)
            self.assertIsNotNone(record, agent)
            self.assertEqual(record.fidelity, "full")
        stats = self.db.ingest(reason="manual")
        self.assertGreaterEqual(stats["bodyCached"], 2)
        for agent, needle in (("workbuddy", "workbuddy contract needle"),
                              ("codebuddy", "codebuddy contract needle")):
            response = self.db.search_bodies(needle, agents=[agent], limit=5)
            self.assertEqual([row["sessionId"] for row in response["results"]], [UUID], agent)
            self.assertEqual(response["results"][0]["snippets"][0].find(needle) >= 0, True)

    def test_trae_local_summary_ndjson(self):
        path = self.home / f".trae-cn/memory/projects/--E-test/session_memory_{TRAE_CLOUD_ID}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "intent": "trae local summary intent",
            "actions": ["edit"], "outcome": "ok",
            "message_summary_time": 1700000000000, "message_id": "m1",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.index.refresh()
        record = self.index.get("trae", TRAE_CLOUD_ID)
        self.assertIsNotNone(record)
        self.assertEqual(record.fidelity, "turn-summary")
        self.assertIn("summary", record.supported_scopes)
        self.db.ingest(reason="manual")
        response = self.db.search_bodies("trae local summary intent", agents=["trae"], limit=5)
        self.assertEqual([row["sessionId"] for row in response["results"]], [TRAE_CLOUD_ID])

    @unittest.skipUnless(_zstd, "zstandard not installed")
    def test_dsh_zstd_projection_and_read(self):
        dsh = self.home / ".dsh"
        log_dir = dsh / "sessions" / "slug" / f"session-{UUID}"
        log_dir.mkdir(parents=True)
        log = log_dir / "session.v4.jsonl.zstd"
        row = {"type": "user/message", "seq": 1, "time": 100,
               "data": {"content": [{"type": "text", "text": "dsh contract needle"}]}}
        line = (json.dumps(row) + "\n").encode("utf-8")
        compressor = _zstd.ZstdCompressor()
        log.write_bytes(compressor.compress(line[:8]) + compressor.compress(line[8:]))
        proj = dsh / "storages/session_projcache/sessions"
        proj.mkdir(parents=True)
        (proj / f"session-{UUID}.json").write_text(json.dumps({
            "record": {"rows": {"title": {"val": "DSH contract"},
                                "workspace": {"val": "E:/cc"}},
                       "identity": {"createdAt": 1000}},
        }), encoding="utf-8")
        self.index.refresh()
        record = self.index.get("dsh", f"session-{UUID}")
        self.assertIsNotNone(record)
        self.assertEqual(record.fidelity, "full")
        events, scanned, partial, truncated = collect_dsh_events(record, max_events=10)
        self.assertEqual([event["text"] for event in events], ["dsh contract needle"])
        self.assertFalse(partial)
        self.assertIsNone(truncated)
        self.db.ingest(reason="manual")
        response = self.db.search_bodies("dsh contract needle", agents=["dsh"], limit=5)
        self.assertEqual([row["sessionId"] for row in response["results"]], [UUID])

    def test_orca_metadata_only(self):
        db_dir = self.home / "AppData/Roaming/Orca"
        db_dir.mkdir(parents=True)
        con = sqlite3.connect(db_dir / "agent-session-domain.db")
        con.execute("CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT)")
        con.execute("INSERT INTO agent_session_records VALUES (?, ?)", (UUID, json.dumps({
            "schemaVersion": 2, "sessionId": UUID, "provider": "claude",
            "location": {"workspaceId": "ws-1::E:/orca/project"},
            "conversationName": "Orca contract", "createdAt": 1796194120254,
            "updatedAt": 1796194120254,
        })))
        con.commit()
        con.close()
        rows = enumerate_orca(self.home)
        self.assertEqual(len(rows), 1)
        record = rows[0]
        self.assertEqual(record.fidelity, "metadata")
        self.assertEqual(record.supported_scopes, ["metadata"])
        self.assertFalse(record.body_available)

    def test_trae_and_workbuddy_cloud_snapshots(self):
        trae_dir = self.db.root / "trae" / "cloud"
        trae_dir.mkdir(parents=True)
        (trae_dir / f"{TRAE_CLOUD_ID}.jsonl").write_text(json.dumps({
            "type": "message", "role": "user", "timestamp": 1,
            "text": "trae cloud contract needle",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        (trae_dir / "index.json").write_text(json.dumps({
            "sessions": {TRAE_CLOUD_ID: {"title": "Trae cloud", "workspace": "E:/w",
                                          "updatedAt": "2026-12-18T00:00:00Z",
                                          "messageCount": 1}},
        }), encoding="utf-8")
        wb_dir = self.db.root / "workbuddy" / "cloud"
        wb_dir.mkdir(parents=True)
        (wb_dir / f"{WB_CLOUD_ID}.jsonl").write_text(json.dumps({
            "type": "message", "role": "assistant", "timestamp": 2,
            "text": "workbuddy cloud contract needle",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        (wb_dir / "index.json").write_text(json.dumps({
            "sessions": {WB_CLOUD_ID: {"title": "WB cloud", "workspace": "E:/w",
                                        "updatedAt": "2026-12-18T00:00:00Z",
                                        "messageCount": 1}},
        }), encoding="utf-8")
        self.index.trae_cloud_dir = trae_dir
        self.index.workbuddy_cloud_dir = wb_dir
        self.index.refresh()
        trae_rec = self.index.get("trae", TRAE_CLOUD_ID)
        wb_rec = self.index.get("workbuddy", WB_CLOUD_ID)
        self.assertIsNotNone(trae_rec)
        self.assertIsNotNone(wb_rec)
        self.assertEqual(trae_rec.fidelity, "full")
        self.assertEqual(wb_rec.fidelity, "full")
        self.db.ingest(reason="manual")
        for query, agent, sid in (
                ("trae cloud contract needle", "trae", TRAE_CLOUD_ID),
                ("workbuddy cloud contract needle", "workbuddy", WB_CLOUD_ID)):
            response = self.db.search_bodies(query, agents=[agent], limit=5)
            self.assertEqual([row["sessionId"] for row in response["results"]], [sid])


if __name__ == "__main__":
    unittest.main()
