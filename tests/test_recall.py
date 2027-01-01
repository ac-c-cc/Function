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
from function_bridge.recall import (  # noqa: E402
    _relevance_confidence, build_recall_query, clean_recall_text, recall,
)
from function_bridge.server import Bridge, Handler, _recall_worker_db  # noqa: E402
from function_bridge.retrieval import rank_documents, tokenize_query  # noqa: E402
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

    def test_build_query_ignores_runtime_and_time_context_sources(self):
        events = [
            {"role": "user", "type": "user/message", "sourceKind": "user",
             "text": "请分析 bridge 召回 ensure 并发启动重复实例的问题"},
            {"role": "assistant", "text": "上次结论是 pid 锁需要覆盖启动全过程。"},
            {"role": "user", "type": "user/message", "sourceKind": "runtime-context",
             "text": "Current runtime context. This snapshot supersedes earlier runtime-context snapshots. " * 4},
            {"role": "user", "type": "user/message", "sourceKind": "time-context",
             "text": "Time sampled while preparing turn 4, step 2: 2027-01-01T10:00:00+08:00"},
            {"role": "user", "type": "user/message", "sourceKind": "compact-checkpoint",
             "text": "This is an automatically generated checkpoint condensing an earlier span."},
        ]
        built = build_recall_query(events, max_events=8, max_chars=1200)
        self.assertNotIn("Current runtime context", built["query"])
        self.assertNotIn("Time sampled", built["query"])
        self.assertNotIn("automatically generated", built["query"])
        self.assertIn("bridge 召回 ensure", built["query"])

    def test_clean_drops_legacy_runtime_prefix_and_wrapper_tags(self):
        raw = ("Current runtime context. old snapshot\n"
               "Time sampled while preparing turn 2\n"
               "<user_query># 跨 agent 历史召回能力 请继续</user_query>")
        cleaned = clean_recall_text(raw)
        self.assertEqual(cleaned, "# 跨 agent 历史召回能力 请继续")
        self.assertNotIn("<user_query>", cleaned)

    def test_build_query_does_not_use_path_only_latest_user(self):
        events = [
            {"role": "user", "text": "对比 bridge 召回和 session-tail 的过滤差异"},
            {"role": "assistant", "text": "上次比较了 source.kind、路径过滤和 tail 回退。"},
            {"role": "user", "text": "e:\\orca\\新建文件夹\\c\\a\\README.md"},
        ]
        built = build_recall_query(events, max_events=8, max_chars=1200)
        self.assertGreater(built["eventsUsed"], 1)
        self.assertIn("source.kind", built["query"])
        self.assertNotEqual(built["query"].strip(), events[2]["text"])

    def test_short_final_user_query_is_not_marked_truncated_by_unused_tail(self):
        # R6: an earlier long assistant message is clipped to build the tail,
        # but the substantive latest user question is returned alone. Only
        # that message's own clipping may set the truncation flag/warning.
        final = "请检查 bridge 数据库断线排查与恢复步骤"
        events = [
            {"role": "assistant", "text": "很长的旧分析。" * 600},
            {"role": "user", "text": final},
        ]
        built = build_recall_query(events, max_events=8, max_chars=1200)
        self.assertEqual(built["eventsUsed"], 1)
        self.assertEqual(built["query"], final)
        self.assertFalse(built["truncated"])

    def test_long_final_user_query_is_still_marked_truncated(self):
        events = [
            {"role": "assistant", "text": "短回答"},
            {"role": "user", "text": "bridge 召回 " * 200},
        ]
        built = build_recall_query(events, max_events=8, max_chars=120)
        self.assertEqual(built["eventsUsed"], 1)
        self.assertTrue(built["truncated"])
        self.assertLessEqual(len(built["query"]), 120)

    def test_summary_events_build_a_query(self):
        events = [{"type": "summary", "role": None, "id": "s1",
                   "intent": "解释 WindowsApps 权限损坏提示",
                   "outcome": "权限配置正常，无需处理",
                   "actions": ["检查 ACL"], "learnings": ["这是编辑器保护行为"]}]
        built = build_recall_query(events, max_events=8, max_chars=1200)
        self.assertEqual(built["eventsUsed"], 1)
        self.assertIn("WindowsApps", built["query"])
        self.assertIn("权限配置正常", built["query"])

    def test_common_cohesive_tokens_are_informative_at_35_percent(self):
        # 30/100 docs contain all three common tokens; with the old 25% DF
        # ceiling they were all non-informative and the topical query returned
        # zero. 35% keeps the cohesive triple usable.
        docs = [
            {"key": i, "body": ("bridge recall plugin " if i < 30 else "unrelated filler text"),
             "title": "", "workspace": "", "updatedAt": ""}
            for i in range(100)
        ]
        ranked = rank_documents("bridge recall plugin", docs)
        self.assertTrue(ranked)
        self.assertEqual(len(ranked[0]["matchedTokens"]), 3)
        self.assertEqual(len(ranked[0]["informativeMatchedTokens"]), 3)

    def test_cohesive_common_query_stays_usable_after_corpus_growth(self):
        # R7: all three tokens are in every one of 40/100 docs, so the absolute
        # 35% DF ceiling marks none informative. The cohesive fallback keeps the
        # query usable at medium rather than suppressing it again.
        docs = [
            {"key": i,
             "body": ("bridge recall plugin " if i < 40 else "unrelated filler text"),
             "title": "", "workspace": "", "updatedAt": ""}
            for i in range(100)
        ]
        ranked = rank_documents("bridge recall plugin", docs)
        self.assertTrue(ranked)
        self.assertEqual(ranked[0]["matchedTokens"], ["bridge", "recall", "plugin"])
        self.assertEqual(ranked[0]["informativeMatchedTokens"], [])
        self.assertEqual(_relevance_confidence(
            ranked[0]["matchedTokens"], ranked[0]["informativeMatchedTokens"],
            ranked[0]["queryTokenCount"]), "medium")

    def test_relevance_confidence_rejects_generic_or_thin_evidence(self):
        # "依据" is a generic wrapper token, so the low-signal query reduces to
        # the single common word "memory" and stays suppressed (not medium).
        self.assertEqual(tokenize_query("memory 依据"), ["memory"])
        self.assertEqual(_relevance_confidence(["memory"], [], 1), "low")
        self.assertEqual(_relevance_confidence([], [], 0), "none")
        self.assertEqual(_relevance_confidence(["bridge"], ["召回"], 3), "low")
        self.assertEqual(_relevance_confidence(
            ["bridge", "snippet", "召回", "锚点"],
            ["snippet", "召回", "锚点"], 4), "high")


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

    def test_summary_candidate_gets_summary_locator_and_role(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            index = SessionIndex(tmp / "root", tmp)
            db = LocalDatabase(tmp / "database", index)
            db.ensure_layout()
            sid = "a" * 24
            cache = db.session_path("trae", sid)
            cache.write_text(json.dumps({
                "agent": "trae", "canonicalSessionId": sid, "fidelity": "turn-summary",
                "cachedAt": "2027-01-01T00:00:00Z", "events": [
                    {"agent": "trae", "id": "summary-1", "role": None, "type": "summary",
                     "intent": "解释 WindowsApps 权限损坏提示",
                     "outcome": "权限 ACL 配置正常，无需处理",
                     "actions": ["检查权限记录"], "learnings": ["编辑器保护行为"]},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            result = recall(db, "WindowsApps 权限 ACL", agents=["trae"], limit=5,
                            redact=True)
            self.assertTrue(result["candidates"])
            top = result["candidates"][0]
            self.assertEqual(top["snippets"][0]["eventSeq"], "summary-1")
            self.assertEqual(top["snippets"][0]["role"], "summary")
            self.assertIn("WindowsApps", top["snippets"][0]["text"])
            self.assertIn("updatedAt", top)
            self.assertIn("confidence", top)


class RecallWorkerCacheTests(unittest.TestCase):
    def test_worker_db_cache_is_reused_and_refreshed_when_meta_changes(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            index = SessionIndex(tmp / "root", tmp)
            db = LocalDatabase(tmp / "database", index)
            db.ensure_layout()
            meta = db.meta_path("workbuddy")
            meta.write_text(json.dumps({"records": []}), encoding="utf-8")
            first = _recall_worker_db(str(db.root), str(tmp / "root"), str(tmp))
            second = _recall_worker_db(str(db.root), str(tmp / "root"), str(tmp))
            self.assertIs(first, second)
            # Any metadata change (even same mtime resolution) changes the
            # size stamp and forces a fresh cached DB/index.
            meta.write_text(json.dumps({"records": []}) + "\n", encoding="utf-8")
            third = _recall_worker_db(str(db.root), str(tmp / "root"), str(tmp))
            self.assertIsNot(first, third)

    def test_preloaded_body_cache_refreshes_when_cache_file_changes(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            index = SessionIndex(tmp / "root", tmp)
            db = LocalDatabase(tmp / "database", index)
            db.ensure_layout()
            path = db.session_path("workbuddy", CURRENT)
            def write(text):
                path.write_text(json.dumps({
                    "agent": "workbuddy", "canonicalSessionId": CURRENT,
                    "fidelity": "full", "cachedAt": "2027-01-01T00:00:00Z",
                    "events": [{"role": "assistant", "text": text}],
                }, ensure_ascii=False), encoding="utf-8")
            write("bridge 旧内容")
            self.assertEqual(db.preload_search_bodies(["workbuddy"]), 1)
            first = db.search_bodies("bridge", agents=["workbuddy"], limit=5)
            self.assertIn("旧内容", first["results"][0]["snippets"][0])
            write("bridge 新内容已更新")
            second = db.search_bodies("bridge", agents=["workbuddy"], limit=5)
            self.assertIn("新内容", second["results"][0]["snippets"][0])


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

    def test_empty_text_is_200_empty_query(self):
        code, payload = self._call("/v2/recall", {"text": ""})
        self.assertEqual(code, 200)
        self.assertEqual(payload["querySource"], "text")
        self.assertEqual(payload["queryLength"], 0)
        self.assertIn("empty_query", payload["warnings"])
        self.assertIsInstance(payload["coverage"]["searchableSessions"], int)
        self.assertEqual(payload["suppressedCandidates"], [])

    def test_text_query_is_truncated_and_marks_warning(self):
        code, payload = self._call("/v2/recall", {
            "text": "WindowsApps 权限 ACL 损坏 " * 400, "maxQueryChars": 100,
        })
        self.assertEqual(code, 200)
        self.assertLessEqual(payload["queryLength"], 100)
        self.assertGreaterEqual(payload["queryLength"], 95)
        self.assertIn("query_truncated", payload["warnings"])
        self.assertIn("coverage", payload)
        self.assertGreaterEqual(payload["coverage"]["records"], 1)

    def test_short_session_tail_user_does_not_get_query_truncated_warning(self):
        final = "请检查 bridge 数据库断线排查与恢复步骤"
        extra = "44444444-4444-4444-4444-444444444444"
        path = self.home / ".workbuddy/projects/proj" / f"{extra}.jsonl"
        rows = [
            {"type": "message", "sessionId": extra, "cwd": "E:\\p",
             "timestamp": 1700000000000, "role": "assistant",
             "content": [{"type": "input_text", "text": "旧的详细分析。" * 800}]},
            {"type": "message", "sessionId": extra, "cwd": "E:\\p",
             "timestamp": 1700000000001, "role": "user",
             "content": [{"type": "input_text", "text": final}]},
        ]
        path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
                        + "\n", encoding="utf-8")
        self.db.ingest(reason="manual")
        code, payload = self._call("/v2/recall", {
            "agent": "workbuddy", "sessionId": extra,
            "maxQueryChars": 120, "limit": 3,
        })
        self.assertEqual(code, 200)
        self.assertEqual(payload["querySource"], "session-tail")
        self.assertEqual(payload["eventsUsed"], 1)
        self.assertEqual(payload["queryLength"], len(final))
        self.assertNotIn("query_truncated", payload["warnings"])

    def test_short_final_user_message_does_not_get_query_truncated_warning(self):
        final = "请检查 bridge 召回在数据库断线时的恢复步骤"
        code, payload = self._call("/v2/recall", {
            "messages": [
                {"role": "assistant", "text": "旧的详细分析。" * 800},
                {"role": "user", "text": final},
            ],
            "maxQueryChars": 120,
        })
        self.assertEqual(code, 200)
        self.assertEqual(payload["querySource"], "messages")
        self.assertEqual(payload["eventsUsed"], 1)
        self.assertEqual(payload["queryLength"], len(final))
        self.assertNotIn("query_truncated", payload["warnings"])

    def test_text_truncation_does_not_split_a_latin_token(self):
        code, payload = self._call("/v2/recall", {
            "text": "bridge recall plugin " * 400, "maxQueryChars": 100,
        })
        self.assertEqual(code, 200)
        self.assertLessEqual(payload["queryLength"], 100)
        self.assertGreaterEqual(payload["queryLength"], 50)
        self.assertIn("query_truncated", payload["warnings"])
        self.assertLessEqual(set(payload["queryTokens"]), {"bridge", "recall", "plugin"})
        self.assertNotIn("pl", payload["queryTokens"])
        self.assertNotIn("br", payload["queryTokens"])

    def test_text_excludes_current_session_when_requested(self):
        code, payload = self._call("/v2/recall", {"text": "退出收尾方案", "limit": 5})
        self.assertEqual(code, 200)
        self.assertIn(CURRENT, [c["sessionId"] for c in payload["candidates"]])
        code, payload = self._call("/v2/recall", {
            "text": "退出收尾方案", "limit": 5,
            "excludeSession": {"agent": "workbuddy", "sessionId": CURRENT},
        })
        self.assertEqual(code, 200)
        self.assertEqual(payload["excludeSession"], ["workbuddy", CURRENT])
        ids = [c["sessionId"] for c in payload["candidates"]]
        self.assertNotIn(CURRENT, ids)
        self.assertIn(TARGET, ids)
        self.assertIn("updatedAt", payload["candidates"][0])

    def test_low_signal_queries_return_no_candidates(self):
        code, payload = self._call("/v2/recall", {"text": "好的"})
        self.assertEqual(code, 200)
        self.assertEqual(payload["returned"], 0)
        self.assertIn("low_signal_query", payload["warnings"])
        code, payload = self._call("/v2/recall", {"text": "继续"})
        self.assertEqual(code, 200)
        self.assertEqual(payload["returned"], 0)
        self.assertIn("low_signal_query", payload["warnings"])

    def test_default_recall_is_redacted(self):
        code, payload = self._call("/v2/recall", {"text": "密码记录"})
        self.assertEqual(code, 200)
        self.assertTrue(payload["redacted"])
        self.assertTrue(payload["candidates"])
        self.assertNotIn("hunter2-secret", json.dumps(payload, ensure_ascii=False))

    def test_session_id_alias_and_granular_errors(self):
        code, payload = self._call("/v2/sessions?limit=10")
        self.assertEqual(code, 200)
        self.assertTrue(payload["sessions"])
        for row in payload["sessions"]:
            self.assertEqual(row.get("sessionId"), row.get("canonicalSessionId"))
        code, payload = self._call("/v2/recall", {"agent": "workbuddy", "sessionId": "a" * 24})
        self.assertEqual(code, 400)
        self.assertEqual(payload["error"], "invalid_sessionId")
        self.assertEqual(payload["reason"], "wrong_agent")
        self.assertEqual(payload.get("actualAgent"), "trae")
        code, payload = self._call("/v2/recall", {"agent": "workbuddy", "sessionId": "nope"})
        self.assertEqual(code, 400)
        self.assertEqual(payload["reason"], "malformed")
        code, payload = self._call("/v2/recall", {
            "agent": "workbuddy", "sessionId": "33333333-3333-3333-3333-333333333333",
        })
        self.assertEqual(code, 404)
        self.assertEqual(payload["error"], "session_not_found")

    def test_exclude_session_validates_format(self):
        code, payload = self._call("/v2/recall", {
            "text": "退出收尾", "excludeSessionId": "nope", "excludeAgent": "workbuddy",
        })
        self.assertEqual(code, 400)
        self.assertEqual(payload["error"], "invalid_excludeSession")


if __name__ == "__main__":
    unittest.main()
