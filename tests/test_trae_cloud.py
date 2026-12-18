"""Tests for the Trae CN cloud session import (snapshots + index + ingest)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge import trae_cloud  # noqa: E402
from function_bridge.local_db import LocalDatabase  # noqa: E402
from function_bridge.session_index import SessionIndex, enumerate_trae_cloud  # noqa: E402

CLOUD_ID = "abcdef0123456789abcdef01"
LOCAL_ID = "abcdef0123456789abcdef02"


def _user_message(mid, text, index=0, created=1700000000000):
    return {
        "message_id": mid, "role": "user", "message_index": index,
        "message_type": "general", "created_at": created,
        "content": json.dumps([{"type": "text", "text_content": text}], ensure_ascii=False),
    }


def _assistant_message(mid, items, index=1, created=1700000001000):
    return {
        "message_id": mid, "role": "assistant", "message_index": index,
        "message_type": "task", "created_at": created,
        "content": json.dumps({"task_id": "task-1", "messages": items}, ensure_ascii=False),
    }


class CloudNormaliseTests(unittest.TestCase):
    def test_normalise_user_assistant_tools_and_finish(self):
        messages = [
            _user_message("m1", "第一个问题"),
            _assistant_message("m2", [
                {"id": "p1", "type": "plan_item",
                 "plan_item": {"tool_call_info": {"name": "thinking", "params": {"x": 1}}}},
                {"id": "p2", "type": "plan_item",
                 "plan_item": {"tool_call_info": {"name": "Read",
                                                  "params": {"file_path": "a.py"}}}},
                {"id": "p3", "type": "plan_item",
                 "plan_item": {"tool_call_info": {"name": "finish",
                                                  "params": {"summary": "最终答复"}}}},
                {"id": "p4", "type": "append_input",
                 "append_input": {"payload": {"data": {"message_contents": [
                     {"Text": "追加输入"}]}}}},
            ]),
        ]
        rows = trae_cloud.normalise_cloud_messages(messages)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "assistant", "user"])
        self.assertEqual(rows[0]["text"], "第一个问题")
        self.assertIn("[tool:Read]", rows[1]["text"])
        self.assertEqual(rows[2]["text"], "最终答复")
        self.assertEqual(rows[3]["text"], "追加输入")
        self.assertTrue(rows[2]["message_id"].endswith(":finish"))


class CloudSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cloud_dir = self.root / "database" / "trae" / "cloud"

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_sessions(self, ids):
        return [{"chat_session_id": sid, "title": f"标题-{sid[:4]}",
                 "created_at": "1700000000000", "updated_at": "1700000005000",
                 "source": {"repo_url": "https://example/repo"},
                 "origin": "mobile"} for sid in ids]

    def test_sync_writes_snapshots_incremental_and_prunes(self):
        sessions = self._fake_sessions([CLOUD_ID, LOCAL_ID])
        messages = {
            CLOUD_ID: [_user_message("m1", "你好")],
            LOCAL_ID: [_user_message("m2", "世界")],
        }
        with mock.patch.object(trae_cloud, "fetch_cloud_sessions", return_value=sessions), \
                mock.patch.object(trae_cloud, "fetch_cloud_messages",
                                  side_effect=lambda token, sid, **kw: messages[sid]) as fetch:
            stats = trae_cloud.sync_trae_cloud(self.cloud_dir, token="t")
            self.assertEqual(stats["sessions"], 2)
            self.assertEqual(stats["written"], 2)
            self.assertEqual(stats["events"], 2)
            self.assertEqual(fetch.call_count, 2)
            index = json.loads((self.cloud_dir / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(index["count"], 2)
            self.assertEqual(index["sessions"][CLOUD_ID]["title"], "标题-abcd")
            lines = (self.cloud_dir / f"{CLOUD_ID}.jsonl").read_text(
                encoding="utf-8").strip().splitlines()
            self.assertEqual(json.loads(lines[0])["text"], "你好")

            again = trae_cloud.sync_trae_cloud(self.cloud_dir, token="t")
            self.assertEqual(again["written"], 0)
            self.assertEqual(again["skipped"], 2)
            self.assertEqual(fetch.call_count, 2)  # unchanged updated_at: no refetch

            # A cloud session that disappeared is pruned from the snapshot dir.
            sessions[:] = [s for s in sessions if s["chat_session_id"] == CLOUD_ID]
            pruned = trae_cloud.sync_trae_cloud(self.cloud_dir, token="t")
            self.assertEqual(pruned["sessions"], 1)
            self.assertFalse((self.cloud_dir / f"{LOCAL_ID}.jsonl").exists())

    def test_token_expired_keeps_unvisited_snapshots(self):
        sessions = self._fake_sessions([CLOUD_ID, LOCAL_ID])
        with mock.patch.object(trae_cloud, "fetch_cloud_sessions", return_value=sessions), \
                mock.patch.object(trae_cloud, "fetch_cloud_messages",
                                  side_effect=lambda token, sid, **kw: [_user_message("m1", "旧")]):
            trae_cloud.sync_trae_cloud(self.cloud_dir, token="t")
        # Both sessions changed; the second fetch hits token_expired.
        for session in sessions:
            session["updated_at"] = "1700000099999"
        calls = {"n": 0}

        def flaky(token, sid, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return [_user_message("m1", "新")]
            raise trae_cloud.CloudError("expired", "token_expired")

        with mock.patch.object(trae_cloud, "fetch_cloud_sessions", return_value=sessions), \
                mock.patch.object(trae_cloud, "fetch_cloud_messages", side_effect=flaky):
            stats = trae_cloud.sync_trae_cloud(self.cloud_dir, token="t")
        self.assertTrue(stats["tokenExpired"])
        self.assertEqual(stats["pruned"], 0)
        self.assertEqual(stats["sessions"], 2)
        self.assertTrue((self.cloud_dir / f"{CLOUD_ID}.jsonl").is_file())
        self.assertTrue((self.cloud_dir / f"{LOCAL_ID}.jsonl").is_file())
        index = json.loads((self.cloud_dir / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["count"], 2)

    def test_incomplete_list_keeps_existing_snapshots(self):
        sessions = self._fake_sessions([CLOUD_ID])
        with mock.patch.object(trae_cloud, "fetch_cloud_sessions", return_value=sessions), \
                mock.patch.object(trae_cloud, "fetch_cloud_messages",
                                  return_value=[_user_message("m1", "旧")]):
            trae_cloud.sync_trae_cloud(self.cloud_dir, token="t")
        with mock.patch.object(trae_cloud, "fetch_cloud_sessions",
                               side_effect=trae_cloud.CloudError("too many pages", "list_incomplete")):
            stats = trae_cloud.sync_trae_cloud(self.cloud_dir, token="t")
        self.assertFalse(stats["ok"])
        self.assertFalse(stats["listComplete"])
        self.assertEqual(stats["errors"][0]["code"], "list_incomplete")
        self.assertEqual(stats["pruned"], 0)
        self.assertTrue((self.cloud_dir / f"{CLOUD_ID}.jsonl").is_file())

    def test_pagination_cap_raises_list_incomplete(self):
        page = {"code": 0, "data": {"items": [{"chat_session_id": CLOUD_ID}],
                                    "next_page_token": "next"}}
        with mock.patch.object(trae_cloud, "CLOUD_MAX_PAGES", 2), \
                mock.patch.object(trae_cloud, "_get_json", return_value=page):
            with self.assertRaises(trae_cloud.CloudError) as ctx:
                trae_cloud.fetch_cloud_sessions("t")
        self.assertEqual(ctx.exception.code, "list_incomplete")

    def test_enumerate_cloud_records(self):
        self.cloud_dir.mkdir(parents=True)
        snapshot = self.cloud_dir / f"{CLOUD_ID}.jsonl"
        snapshot.write_text(json.dumps({"message_id": "m1", "role": "user",
                                        "timestamp": 1700000000000, "text": "hi"},
                                       ensure_ascii=False) + "\n", encoding="utf-8")
        (self.cloud_dir / "index.json").write_text(json.dumps({
            "sessions": {CLOUD_ID: {
                "sessionId": CLOUD_ID, "title": "云端会话", "workspace": "https://example/repo",
                "createdAt": "2023-11-14T22:13:20Z", "updatedAt": "2023-11-14T22:13:25Z",
                "messageCount": 1, "eventCount": 1,
            }}
        }), encoding="utf-8")
        rows = enumerate_trae_cloud(self.cloud_dir)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].agent, "trae")
        self.assertEqual(rows[0].canonical_id, CLOUD_ID)
        self.assertEqual(rows[0].fidelity, "full")
        self.assertTrue(rows[0].body_available)
        self.assertEqual(rows[0].title, "云端会话")

    def test_cloud_records_are_ingested_with_local_trae(self):
        # Local turn-summary session and a cloud snapshot coexist under trae/.
        local = self.root / ".trae-cn/memory/projects/-e-proj--p2-abc/20261213"
        local.mkdir(parents=True)
        (local / f"session_memory_{LOCAL_ID}.jsonl").write_text(json.dumps({
            "intent": "本地摘要", "actions": [], "outcome": "ok",
            "message_summary_time": 1700000000000, "message_id": "s1",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        self.cloud_dir.mkdir(parents=True)
        (self.cloud_dir / f"{CLOUD_ID}.jsonl").write_text("\n".join([
            json.dumps({"message_id": "m1", "role": "user",
                        "timestamp": 1700000000000, "text": "云端问题"},
                       ensure_ascii=False),
            json.dumps({"message_id": "m2:finish", "role": "assistant",
                        "timestamp": 1700000001000, "text": "云端答复"},
                       ensure_ascii=False),
        ]) + "\n", encoding="utf-8")
        (self.cloud_dir / "index.json").write_text(json.dumps({
            "sessions": {CLOUD_ID: {
                "sessionId": CLOUD_ID, "title": "云端会话", "workspace": "https://example/repo",
                "createdAt": "2023-11-14T22:13:20Z", "updatedAt": "2023-11-14T22:13:25Z",
                "messageCount": 2, "eventCount": 2,
            }}
        }), encoding="utf-8")

        index = SessionIndex(self.root / "bridge", self.root)
        index.trae_cloud_dir = self.cloud_dir
        db = LocalDatabase(self.root / "database", index)
        db.ensure_layout()
        stats = db.ingest(reason="manual")
        self.assertEqual(stats["agents"]["trae"], 2)
        self.assertEqual(stats["bodyCached"], 2)

        cloud_rec = index.get("trae", CLOUD_ID)
        local_rec = index.get("trae", LOCAL_ID)
        self.assertEqual(cloud_rec.fidelity, "full")
        self.assertEqual(local_rec.fidelity, "turn-summary")

        cached = db.read_cached("trae", CLOUD_ID)
        self.assertEqual([e["text"] for e in cached["events"]], ["云端问题", "云端答复"])
        self.assertEqual(cached["events"][0]["agent"], "trae")
        summary = db.read_cached("trae", LOCAL_ID)
        self.assertEqual(summary["events"][0]["type"], "summary")
        self.assertEqual(summary["events"][0]["intent"], "本地摘要")

    def test_cloud_sync_hook_is_best_effort(self):
        index = SessionIndex(self.root / "bridge", self.root)
        db = LocalDatabase(self.root / "database", index)
        db.ensure_layout()
        db.cloud_sync = lambda: {"sessions": 0, "written": 0, "skipped": 0, "events": 0}
        stats = db.ingest(reason="manual")
        self.assertEqual(stats["cloud"]["sessions"], 0)

        def boom():
            raise RuntimeError("network down")

        db.cloud_sync = boom
        stats = db.ingest(reason="manual")
        self.assertIn("network down", stats["cloud"]["error"])
        self.assertEqual(stats["reason"], "manual")


if __name__ == "__main__":
    unittest.main()
