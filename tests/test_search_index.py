"""Tests for the derived SQLite FTS5 index and its write-path hooks."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge import search_index  # noqa: E402
from function_bridge.local_db import LocalDatabase, collect_events  # noqa: E402
from function_bridge.search_eval import build_eval_db, load_fixture  # noqa: E402
from function_bridge.search_index import (  # noqa: E402
    index_path, search_index_status, sync_search_index,
)
from function_bridge.session_index import SessionIndex  # noqa: E402

UUID = "11111111-1111-1111-1111-111111111111"


class SearchIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fixture = load_fixture()
        self.db = build_eval_db(self.fixture["documents"], self.root)
        self.dbroot = self.db.root

    def tearDown(self):
        self.tmp.cleanup()

    def test_sync_indexes_bodies_and_matches_json_backend(self):
        stats = sync_search_index(self.dbroot, acquire_lock=False)
        self.assertEqual(stats["updated"], len(self.fixture["documents"]))
        self.assertEqual(stats["indexedSessions"], len(self.fixture["documents"]))
        self.assertTrue(index_path(self.dbroot).is_file())
        for item in self.fixture["queries"]:
            query = item["query"]
            expected = item.get("expected", [])
            json_resp = self.db.search_bodies(query, limit=5, backend="json")
            index_resp = self.db.search_bodies(query, limit=5, backend="index")
            self.assertEqual(json_resp["searchBackend"], "json-scan")
            self.assertFalse(json_resp["searchDegraded"])
            json_ids = [row["sessionId"] for row in json_resp["results"]]
            index_ids = [row["sessionId"] for row in index_resp["results"]]
            self.assertEqual(json_ids, index_ids, query)
            for session_id in expected:
                self.assertIn(session_id, index_ids, query)
            if expected:
                self.assertEqual(index_resp["searchBackend"], "sqlite-fts5")
            else:
                self.assertEqual(index_ids, [])
        status = search_index_status(self.dbroot)
        self.assertTrue(status["exists"])
        self.assertEqual(status["rows"], len(self.fixture["documents"]))

    def test_deleted_or_emptied_cache_removes_index_row(self):
        sync_search_index(self.dbroot, acquire_lock=False)
        cache = self.db.agent_dir("dsh") / "sessions" / "dsh-coffee.json"
        cache.unlink()
        stats = sync_search_index(self.dbroot, acquire_lock=False)
        self.assertEqual(stats["deleted"], 1)
        resp = self.db.search_bodies("冰美式咖啡", limit=5, backend="index")
        self.assertNotIn("dsh-coffee", [row["sessionId"] for row in resp["results"]])
        # Emptying events also removes the searchable row on the next sync.
        cache2 = self.db.agent_dir("workbuddy") / "sessions" / "workbuddy-cloud.json"
        cache2.write_text(json.dumps({
            "agent": "workbuddy", "canonicalSessionId": "workbuddy-cloud",
            "fidelity": "full", "events": [],
        }, ensure_ascii=False), encoding="utf-8")
        stats2 = sync_search_index(self.dbroot, acquire_lock=False)
        self.assertGreaterEqual(stats2["updated"], 1)
        resp2 = self.db.search_bodies("ACP session/load", limit=5, backend="index")
        self.assertNotIn("workbuddy-cloud", [row["sessionId"] for row in resp2["results"]])

    def test_version_mismatch_rebuilds_index(self):
        sync_search_index(self.dbroot, acquire_lock=False)
        import sqlite3
        con = sqlite3.connect(str(index_path(self.dbroot)))
        con.execute("UPDATE index_meta SET value='999' WHERE key='version'")
        con.commit()
        con.close()
        stats = sync_search_index(self.dbroot, acquire_lock=False)
        self.assertEqual(stats["version"], search_index.SEARCH_INDEX_VERSION)
        resp = self.db.search_bodies("冰美式咖啡", limit=5, backend="index")
        self.assertIn("dsh-coffee", [row["sessionId"] for row in resp["results"]])

    def test_missing_index_falls_back_to_json_scan(self):
        resp = self.db.search_bodies("我下午想喝点冰的咖啡", limit=5, backend="auto")
        self.assertEqual(resp["searchBackend"], "json-scan")
        self.assertFalse(resp["searchDegraded"])
        forced = self.db.search_bodies("我下午想喝点冰的咖啡", limit=5, backend="index")
        self.assertTrue(forced["searchDegraded"])
        self.assertEqual(forced["results"][0]["sessionId"], "dsh-coffee")

    def test_tokenless_character_matches_stay_out_of_both_backends(self):
        documents = [
            {"id": "real", "agent": "dsh", "title": "",
             "text": "用户喜欢喝冰美式咖啡，常去楼下。"},
            {"id": "spaced", "agent": "dsh", "title": "",
             "text": "冰 美 式 咖 啡"},
        ]
        with tempfile.TemporaryDirectory() as raw:
            db = build_eval_db(documents, Path(raw))
            sync_search_index(db.root, acquire_lock=False)
            for backend in ("json", "index"):
                out = db.search_bodies("冰美式咖啡", limit=5, backend=backend)
                self.assertEqual([row["sessionId"] for row in out["results"]], ["real"],
                                 backend)

    def test_capped_candidates_fall_back_to_json_scan(self):
        from unittest.mock import patch
        from function_bridge.search_index import search_candidates
        sync_search_index(self.dbroot, acquire_lock=False)
        capped = search_candidates(self.dbroot, "bridge", limit=1)
        self.assertIsNotNone(capped)
        self.assertTrue(capped["truncated"])
        with patch("function_bridge.local_db.CANDIDATE_LIMIT", 1):
            resp = self.db.search_bodies("bridge", limit=5, backend="index")
        self.assertEqual(resp["searchBackend"], "json-scan")
        self.assertTrue(resp["searchDegraded"])
        self.assertTrue(resp["returned"] > 0)

    def test_ingest_and_update_on_access_hooks_keep_index_fresh(self):
        # A workbuddy source file under the temp home; ingest caches + indexes it.
        source = self.root / ".workbuddy/projects/proj" / f"{UUID}.jsonl"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(json.dumps({
            "type": "message", "sessionId": UUID, "cwd": "E:\\p",
            "timestamp": 1700000000000, "role": "user",
            "content": [{"type": "text", "text": "旧内容 alpha"}],
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        index = SessionIndex(self.root / "bridge", self.root)
        db = LocalDatabase(self.root / "local-db", index)
        db.ensure_layout()
        stats = db.ingest(reason="manual")
        self.assertEqual(stats["bodyCached"], 1)
        self.assertIn("searchIndex", stats)
        self.assertTrue(index_path(db.root).is_file())
        found = db.search_bodies("alpha", limit=5)
        self.assertEqual(found["searchBackend"], "sqlite-fts5")
        self.assertEqual(found["results"][0]["sessionId"], UUID)
        # On-access cache write updates the derived index for that one session.
        source.write_text(json.dumps({
            "type": "message", "sessionId": UUID, "cwd": "E:\\p",
            "timestamp": 1700000001000, "role": "user",
            "content": [{"type": "text", "text": "新内容 omega"}],
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        db.session_path("workbuddy", UUID).unlink()
        index.refresh(agents=["workbuddy"])
        rec = index.get("workbuddy", UUID)
        events, scanned, partial, truncated = collect_events(rec)
        self.assertTrue(db.update_on_access("workbuddy", rec, events,
                                            scanned=scanned, partial=partial,
                                            truncated=truncated))
        found_new = db.search_bodies("omega", limit=5)
        self.assertEqual(found_new["searchBackend"], "sqlite-fts5")
        self.assertEqual(found_new["results"][0]["sessionId"], UUID)
        self.assertEqual(db.search_bodies("alpha", limit=5)["returned"], 0)


if __name__ == "__main__":
    unittest.main()
