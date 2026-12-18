"""Tests for POST /v2/recall (automatic recall from conversation tails)."""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.local_db import LocalDatabase  # noqa: E402
from function_bridge.recall import build_recall_query, clean_recall_text, recall  # noqa: E402
from function_bridge.server import Bridge, Handler  # noqa: E402
from function_bridge.session_index import SessionIndex  # noqa: E402

CURRENT = "11111111-1111-1111-1111-111111111111"
TARGET = "22222222-2222-2222-2222-222222222222"


def _write_messages(path: Path, session_id: str, texts: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for index, text in enumerate(texts):
        rows.append(json.dumps({
            "type": "message", "sessionId": session_id, "cwd": "E:\\p",
            "timestamp": 1700000000000 + index, "role": "user",
            "content": [{"type": "input_text", "text": text}],
        }, ensure_ascii=False))
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


class RecallQueryTests(unittest.TestCase):
    def test_clean_strips_injected_blocks_and_markers(self):
        raw = ("<system-reminder>secret reminder</system-reminder>\n"
               "# AGENTS.md\nreconstructed-memory\n真正的用户问题\n"
               "[tool:shell] ls\n尾巴")
        cleaned = clean_recall_text(raw)
        self.assertIn("真正的用户问题", cleaned)
        self.assertIn("尾巴", cleaned)
        self.assertNotIn("secret reminder", cleaned)
        self.assertNotIn("AGENTS.md", cleaned)
        self.assertNotIn("reconstructed-memory", cleaned)
        self.assertNotIn("[tool:", cleaned)

    def test_build_query_uses_only_human_tail(self):
        events = [{"role": "system", "text": "ignore"},
                  {"role": "tool", "text": "tool output"}]
        for index in range(12):
            events.append({"role": "user" if index % 2 == 0 else "assistant",
                           "text": f"msg-{index}"})
        built = build_recall_query(events, max_events=3, max_chars=200)
        self.assertEqual(built["eventsUsed"], 3)
        self.assertEqual(built["query"], "msg-9\nmsg-10\nmsg-11")
        self.assertNotIn("ignore", built["query"])
        long_built = build_recall_query(
            [{"role": "user", "text": "a" * 100 + "TAIL"}], max_chars=10)
        self.assertEqual(long_built["query"], "aaaaaaTAIL")

    def test_build_query_caps_long_assistant_and_keeps_user(self):
        events = [
            {"role": "user", "text": "尝试bridge新功能"},
            {"role": "assistant", "text": "## 结论\n" + "噪声" * 900},
        ]
        built = build_recall_query(events, max_events=8, max_chars=300)
        self.assertEqual(built["eventsUsed"], 2)
        self.assertIn("尝试bridge新功能", built["query"])
        self.assertIn("## 结论", built["query"])
        self.assertLessEqual(len(built["query"]), 300)
        cleaned = clean_recall_text("<reconstructed-memory>秘密记忆</reconstructed-memory>\n"
                                    "<compacted-summary>旧摘要</compacted-summary>\n"
                                    "(记忆依据: mem_1, mem_2)\n"
                                    "The working directory changed from X to Y\n真正的需求")
        self.assertEqual(cleaned, "真正的需求")

    def test_build_query_prefers_substantive_latest_user_message(self):
        events = [
            {"role": "user", "text": "旧问题"},
            {"role": "assistant", "text": "## 结论\n" + "技术细节 " * 200},
            {"role": "user", "text": "跨 agent 接续工作：自动召回历史会话里的方案和约定，发现的问题请修复"},
            {"role": "assistant", "text": "已修复，但还有遗留项"},
        ]
        built = build_recall_query(events, max_events=8, max_chars=1200)
        self.assertEqual(built["eventsUsed"], 1)
        self.assertEqual(built["query"], events[2]["text"])
        self.assertNotIn("技术细节", built["query"])
        self.assertNotIn("旧问题", built["query"])

    def test_clean_strips_reconstructed_memory_block(self):
        raw = ("<reconstructed-memory>\n旧的方案和结论\n</reconstructed-memory>\n"
               "当前任务正文")
        cleaned = clean_recall_text(raw)
        self.assertNotIn("旧的方案", cleaned)
        self.assertIn("当前任务正文", cleaned)


class RecallSnippetTests(unittest.TestCase):
    def test_snippets_anchor_on_the_matched_user_assistant_event(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            index = SessionIndex(tmp / "root", tmp)
            db = LocalDatabase(tmp / "database", index)
            db.ensure_layout()
            sid = CURRENT
            cache = db.session_path("workbuddy", sid)
            cache.write_text(json.dumps({
                "agent": "workbuddy", "canonicalSessionId": sid, "fidelity": "full",
                "cachedAt": "2026-12-18T08:00:00Z", "events": [
                    {"agent": "workbuddy", "id": "sys-1", "role": "system",
                     "text": "bridge 系统提示词"},
                    {"agent": "workbuddy", "id": "asst-1", "role": "assistant",
                     "text": "结论：bridge 方案保留快照游标与帧索引，不改读取协议。"},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            result = recall(db, "bridge 快照游标 帧索引", agents=["workbuddy"], limit=5)
            self.assertTrue(result["candidates"])
            top = result["candidates"][0]
            self.assertEqual(top["snippets"][0]["eventSeq"], "asst-1")
            self.assertEqual(top["snippets"][0]["role"], "assistant")
            self.assertNotIn("系统提示词", top["snippets"][0]["text"])
            for snippet in top["snippets"]:
                self.assertIn(snippet["role"], {"user", "assistant", None})


class RecallEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.dbroot = self.home / "database"
        projects = self.home / ".workbuddy/projects/proj"
        _write_messages(projects / f"{CURRENT}.jsonl", CURRENT, [
            "<system-reminder>ignore this reminder</system-reminder>\n请回忆退出收尾方案",
        ])
        _write_messages(projects / f"{TARGET}.jsonl", TARGET, [
            "有界退出方案：进程退出时先停止 watcher，再做有界收尾入库，最后关闭 HTTP 服务。",
            "密码记录 password: hunter2-secret 需要脱敏",
        ])
        self.index = SessionIndex(self.home / "root", self.home)
        self.db = LocalDatabase(self.dbroot, self.index)
        self.db.ensure_layout()
        self.db.ingest(reason="manual")
        self.bridge = Bridge(self.home / "bridge", self.home / ".dsh", "token",
                             session_index=self.index,
                             allowed_agents=["workbuddy", "dsh"],
                             read_only_token="readonly", local_db=self.db)
        self.previous_bridge = getattr(Handler, "bridge", None)
        Handler.bridge = self.bridge
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        Handler.bridge = self.previous_bridge
        self.tmp.cleanup()

    def _call(self, path, body=None, token="token"):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     data=data, method="POST" if data else "GET")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def test_recall_from_session_tail_excludes_current_session(self):
        code, payload = self._call("/v2/recall", {
            "agent": "workbuddy", "sessionId": CURRENT, "limit": 5,
        })
        self.assertEqual(code, 200)
        self.assertEqual(payload["querySource"], "session-tail")
        self.assertEqual(payload["eventsUsed"], 1)
        self.assertIn("退出", payload["queryTokens"])
        self.assertNotIn("ignore", " ".join(payload["queryTokens"]))
        self.assertEqual(payload["excludeSession"], ["workbuddy", CURRENT])
        ids = [item["sessionId"] for item in payload["candidates"]]
        self.assertIn(TARGET, ids)
        self.assertNotIn(CURRENT, ids)
        top = payload["candidates"][0]
        self.assertTrue(top["snippets"])
        self.assertTrue(top["snippets"][0]["text"])
        self.assertIn("source", top)
        audit = (self.home / "bridge" / "audit.jsonl").read_text(encoding="utf-8")
        lines = [json.loads(line) for line in audit.strip().splitlines()]
        recall_events = [line for line in lines if line.get("event") == "recall"]
        self.assertTrue(recall_events)
        self.assertNotIn("退出收尾", json.dumps(recall_events[-1], ensure_ascii=False))
        self.assertIn("queryHmac", recall_events[-1])

    def test_recall_from_messages_and_text_and_redaction(self):
        code, payload = self._call("/v2/recall", {
            "messages": [
                {"role": "system", "text": "system secret"},
                {"role": "tool", "text": "tool output"},
                {"role": "user", "text": "<system-reminder>x</system-reminder>\n查退出收尾"},
            ],
            "limit": 5, "redact": True,
        })
        self.assertEqual(code, 200)
        self.assertEqual(payload["querySource"], "messages")
        self.assertEqual(payload["eventsUsed"], 1)
        self.assertTrue(payload["redacted"])
        self.assertTrue(payload["candidates"])
        self.assertNotIn("system", payload["queryTokens"])
        code, payload = self._call("/v2/recall", {
            "text": "密码记录 password: hunter2-secret", "redact": True,
        })
        self.assertEqual(code, 200)
        self.assertEqual(payload["querySource"], "text")
        self.assertNotIn("hunter2-secret", json.dumps(payload, ensure_ascii=False))

    def test_recall_validation_and_scope(self):
        code, payload = self._call("/v2/recall", {})
        self.assertEqual(code, 400)
        self.assertEqual(payload["error"], "bad_request")
        code, payload = self._call("/v2/recall", {
            "agent": "workbuddy", "sessionId": "33333333-3333-3333-3333-333333333333",
        })
        self.assertEqual(code, 404)
        code, payload = self._call("/v2/recall", {"text": "退出", "agents": ["trae"]})
        self.assertEqual(code, 403)
        self.assertEqual(payload["error"], "agent_not_allowed")
        code, payload = self._call("/v2/recall", {"text": "退出"}, token="readonly")
        self.assertEqual(code, 200)
        self.assertTrue(payload["redacted"])

    def test_empty_query_returns_no_candidates(self):
        code, payload = self._call("/v2/recall", {"messages": [{"role": "tool", "text": "x"}]})
        self.assertEqual(code, 200)
        self.assertEqual(payload["returned"], 0)
        self.assertIn("empty_query", payload["warnings"])


if __name__ == "__main__":
    unittest.main()
