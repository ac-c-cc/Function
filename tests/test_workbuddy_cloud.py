"""Tests for the WorkBuddy cloud conversation archive."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge import workbuddy_cloud  # noqa: E402
from function_bridge.local_db import LocalDatabase  # noqa: E402
from function_bridge.session_index import SessionIndex, enumerate_workbuddy_cloud  # noqa: E402

CLOUD_ID = "2127816849247547392"
CLOUD_ID_2 = "2127790646503534592"
LOCAL_ID = "11111111-1111-1111-1111-111111111111"


def _update(update_kind, **fields):
    data = {"sessionUpdate": update_kind}
    data.update(fields)
    return data


def _history(updates):
    return {"updates": updates, "cwd": "/workspace", "sessionId": "s"}


class AcpNormaliseTests(unittest.TestCase):
    def test_normalise_merges_chunks_and_skips_noise(self):
        updates = [
            _update("session_info_update", _meta={"codebuddy.ai": {"status": "completed"}}),
            _update("user_message_chunk", messageId="u1",
                    content={"type": "text", "text": "第一个问题"}),
            _update("agent_thought_chunk", messageId="t1",
                    content={"type": "text", "text": "内部思考"}),
            _update("tool_call", toolCallId="c1", kind="execute", title="ls -la",
                    rawInput={"command": "ls -la"}, status="in_progress"),
            _update("tool_call_update", toolCallId="c1", status="completed",
                    rawOutput={"stdout": "..."}),
            _update("agent_message_chunk", messageId="a1",
                    content={"type": "text", "text": "最终"}),
            _update("agent_message_chunk", messageId="a1",
                    content={"type": "text", "text": "答复"}),
            _update("usage_update", used=10),
        ]
        rows = workbuddy_cloud.normalise_acp_updates(updates)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant", "assistant"])
        self.assertEqual(rows[0]["text"], "第一个问题")
        self.assertIn("[tool:execute] ls -la", rows[1]["text"])
        self.assertEqual(rows[2]["text"], "最终答复")
        self.assertFalse(any("内部思考" in r["text"] for r in rows))

    def test_tool_text_is_bounded(self):
        updates = [_update("tool_call", toolCallId="c1", kind="execute",
                           title="x" * 5000, rawInput={"a": "y" * 5000})]
        rows = workbuddy_cloud.normalise_acp_updates(updates)
        self.assertLessEqual(len(rows[0]["text"]), workbuddy_cloud.TOOL_TEXT_MAX + 1)


class CloudSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cloud_dir = self.root / "database" / "workbuddy" / "cloud"

    def tearDown(self):
        self.tmp.cleanup()

    def _conversations(self, ids=(CLOUD_ID, CLOUD_ID_2)):
        return [{"id": cid, "name": f"云端-{cid[:4]}", "status": "completed",
                 "conversationOrigin": "workbuddy-app", "mode": "craft",
                 "createdAt": "2026-12-02T01:27:25+08:00",
                 "updatedAt": "2026-12-02T01:28:04+08:00"} for cid in ids]

    def test_sync_writes_snapshots_incremental_and_prunes(self):
        conversations = self._conversations()
        histories = {
            CLOUD_ID: _history([_update("user_message_chunk", messageId="u1",
                                        content={"type": "text", "text": "你好"})]),
            CLOUD_ID_2: _history([_update("agent_message_chunk", messageId="a1",
                                          content={"type": "text", "text": "世界"})]),
        }
        with mock.patch.object(workbuddy_cloud, "load_workbuddy_auth",
                               return_value={"token": "t", "uid": "u", "domain": "d"}), \
                mock.patch.object(workbuddy_cloud, "fetch_cloud_conversations",
                                  return_value=conversations), \
                mock.patch.object(workbuddy_cloud, "fetch_cloud_history",
                                  side_effect=lambda auth, conv, **kw: histories[conv["id"]]) as fetch:
            stats = workbuddy_cloud.sync_workbuddy_cloud(self.cloud_dir)
            self.assertEqual(stats["sessions"], 2)
            self.assertEqual(stats["written"], 2)
            self.assertEqual(stats["events"], 2)
            self.assertEqual(fetch.call_count, 2)
            index = json.loads((self.cloud_dir / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(index["count"], 2)
            self.assertEqual(index["sessions"][CLOUD_ID]["workspace"], "/workspace")
            lines = (self.cloud_dir / f"{CLOUD_ID}.jsonl").read_text(
                encoding="utf-8").strip().splitlines()
            self.assertEqual(json.loads(lines[0])["text"], "你好")

            again = workbuddy_cloud.sync_workbuddy_cloud(self.cloud_dir)
            self.assertEqual(again["written"], 0)
            self.assertEqual(again["skipped"], 2)
            self.assertEqual(fetch.call_count, 2)

            conversations[:] = [c for c in conversations if c["id"] == CLOUD_ID]
            pruned = workbuddy_cloud.sync_workbuddy_cloud(self.cloud_dir)
            self.assertEqual(pruned["sessions"], 1)
            self.assertFalse((self.cloud_dir / f"{CLOUD_ID_2}.jsonl").exists())

    def test_history_error_keeps_previous_snapshot(self):
        conversations = self._conversations(ids=(CLOUD_ID,))
        good = _history([_update("user_message_chunk", messageId="u1",
                                 content={"type": "text", "text": "旧内容"})])
        with mock.patch.object(workbuddy_cloud, "load_workbuddy_auth",
                               return_value={"token": "t", "uid": "u", "domain": "d"}), \
                mock.patch.object(workbuddy_cloud, "fetch_cloud_conversations",
                                  return_value=conversations), \
                mock.patch.object(workbuddy_cloud, "fetch_cloud_history", return_value=good):
            workbuddy_cloud.sync_workbuddy_cloud(self.cloud_dir)
        conversations[0]["updatedAt"] = "2026-12-03T00:00:00+08:00"
        with mock.patch.object(workbuddy_cloud, "load_workbuddy_auth",
                               return_value={"token": "t", "uid": "u", "domain": "d"}), \
                mock.patch.object(workbuddy_cloud, "fetch_cloud_conversations",
                                  return_value=conversations), \
                mock.patch.object(workbuddy_cloud, "fetch_cloud_history",
                                  side_effect=workbuddy_cloud.CloudError("boom", "network")):
            stats = workbuddy_cloud.sync_workbuddy_cloud(self.cloud_dir)
        self.assertEqual(stats["errors"][0]["code"], "network")
        self.assertEqual(stats["sessions"], 1)
        lines = (self.cloud_dir / f"{CLOUD_ID}.jsonl").read_text(
            encoding="utf-8").strip().splitlines()
        self.assertEqual(json.loads(lines[0])["text"], "旧内容")

    def test_incomplete_list_keeps_existing_snapshots(self):
        conversations = self._conversations(ids=(CLOUD_ID, CLOUD_ID_2))
        history = _history([_update("user_message_chunk", messageId="u1",
                                    content={"type": "text", "text": "旧内容"})])
        auth = {"token": "t", "uid": "u", "domain": "d"}
        with mock.patch.object(workbuddy_cloud, "load_workbuddy_auth", return_value=auth), \
                mock.patch.object(workbuddy_cloud, "fetch_cloud_conversations",
                                  return_value=conversations), \
                mock.patch.object(workbuddy_cloud, "fetch_cloud_history", return_value=history):
            workbuddy_cloud.sync_workbuddy_cloud(self.cloud_dir)
        with mock.patch.object(workbuddy_cloud, "load_workbuddy_auth", return_value=auth), \
                mock.patch.object(workbuddy_cloud, "fetch_cloud_conversations",
                                  side_effect=workbuddy_cloud.CloudError("too many pages",
                                                                         "list_incomplete")):
            stats = workbuddy_cloud.sync_workbuddy_cloud(self.cloud_dir)
        self.assertFalse(stats["ok"])
        self.assertFalse(stats["listComplete"])
        self.assertEqual(stats["errors"][0]["code"], "list_incomplete")
        self.assertEqual(stats["pruned"], 0)
        self.assertEqual(stats["sessions"], 2)
        self.assertTrue((self.cloud_dir / f"{CLOUD_ID}.jsonl").is_file())
        self.assertTrue((self.cloud_dir / f"{CLOUD_ID_2}.jsonl").is_file())

    def test_conversation_list_pagination_cap_raises(self):
        page = {"code": 0, "data": {"conversations": [{"id": CLOUD_ID}],
                                    "pagination": {"page": 1, "hasNext": True}}}
        with mock.patch.object(workbuddy_cloud, "CLOUD_MAX_PAGES", 2), \
                mock.patch.object(workbuddy_cloud, "_get_json", return_value=page):
            with self.assertRaises(workbuddy_cloud.CloudError) as ctx:
                workbuddy_cloud.fetch_cloud_conversations(
                    {"token": "t", "uid": "u", "domain": "d"})
        self.assertEqual(ctx.exception.code, "list_incomplete")

    def test_conversation_list_pagination(self):
        pages = {
            1: {"code": 0, "data": {"conversations": [{"id": CLOUD_ID}],
                                    "pagination": {"page": 1, "hasNext": True}}},
            2: {"code": 0, "data": {"conversations": [{"id": CLOUD_ID_2}],
                                    "pagination": {"page": 2, "hasNext": False}}},
        }
        with mock.patch.object(workbuddy_cloud, "_get_json",
                               side_effect=lambda url, auth, timeout: pages[int(url.split("page=")[1].split("&")[0])]):
            items = workbuddy_cloud.fetch_cloud_conversations({"token": "t", "uid": "u", "domain": "d"})
        self.assertEqual([i["id"] for i in items], [CLOUD_ID, CLOUD_ID_2])

    def test_missing_exe_reports_exe_missing(self):
        with self.assertRaises(workbuddy_cloud.CloudError) as ctx:
            workbuddy_cloud.load_workbuddy_auth(
                home=self.root / "wb-home", exe=self.root / "missing.exe")
        self.assertEqual(ctx.exception.code, "exe_missing")


class CloudDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cloud_dir = self.root / "database" / "workbuddy" / "cloud"

    def tearDown(self):
        self.tmp.cleanup()

    def test_cloud_sessions_enumerated_and_cached(self):
        local = self.root / ".workbuddy/projects/proj"
        local.mkdir(parents=True)
        (local / f"{LOCAL_ID}.jsonl").write_text(json.dumps({
            "type": "message", "sessionId": LOCAL_ID, "cwd": "E:\\p",
            "timestamp": 1700000000000, "role": "user",
            "content": [{"type": "text", "text": "本地消息"}],
        }, ensure_ascii=False) + "\n", encoding="utf-8")

        self.cloud_dir.mkdir(parents=True)
        (self.cloud_dir / f"{CLOUD_ID}.jsonl").write_text("\n".join([
            json.dumps({"message_id": "u1", "role": "user", "text": "云端问题"}, ensure_ascii=False),
            json.dumps({"message_id": "a1", "role": "assistant", "text": "云端答复"}, ensure_ascii=False),
        ]) + "\n", encoding="utf-8")
        (self.cloud_dir / "index.json").write_text(json.dumps({
            "sessions": {CLOUD_ID: {
                "sessionId": CLOUD_ID, "title": "云端会话", "workspace": "/workspace",
                "createdAt": "2026-12-02T01:27:25+08:00", "updatedAt": "2026-12-02T01:28:04+08:00",
                "messageCount": 2, "eventCount": 2,
            }}
        }, ensure_ascii=False), encoding="utf-8")

        records = enumerate_workbuddy_cloud(self.cloud_dir)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].canonical_id, CLOUD_ID)
        self.assertEqual(records[0].fidelity, "full")

        index = SessionIndex(self.root / "bridge", self.root)
        index.workbuddy_cloud_dir = self.cloud_dir
        db = LocalDatabase(self.root / "database", index)
        db.ensure_layout()
        stats = db.ingest(reason="manual")
        self.assertEqual(stats["agents"]["workbuddy"], 2)
        self.assertEqual(stats["bodyCached"], 2)

        cloud_rec = index.get("workbuddy", CLOUD_ID)
        self.assertIsNotNone(cloud_rec)
        self.assertEqual(cloud_rec.fidelity, "full")
        cached = db.read_cached("workbuddy", CLOUD_ID)
        self.assertEqual([e["text"] for e in cached["events"]], ["云端问题", "云端答复"])
        self.assertEqual(cached["events"][0]["agent"], "workbuddy")
        local_cached = db.read_cached("workbuddy", LOCAL_ID)
        self.assertEqual(local_cached["events"][0]["text"], "本地消息")


if __name__ == "__main__":
    unittest.main()
