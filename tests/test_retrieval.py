"""Tests for multi-channel retrieval, evaluation fixture and legacy fields."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.local_db import LocalDatabase  # noqa: E402
from function_bridge.retrieval import (  # noqa: E402
    RRF_K, length_factor, query_cjk_chars, rank_documents, time_factor, tokenize_query,
)
from function_bridge.search_eval import (  # noqa: E402
    api_schema, build_eval_db, coverage_report, evaluate, evaluate_fixture, load_fixture,
    legacy_search,
)
from function_bridge.session_index import SessionIndex, SessionRecord  # noqa: E402


class TokenizeTests(unittest.TestCase):
    def test_cjk_bigrams_and_latin_words(self):
        tokens = tokenize_query("请检查 bridge/database 的中文分词")
        self.assertIn("bridge", tokens)
        self.assertIn("database", tokens)
        self.assertIn("中文", tokens)
        self.assertIn("文分", tokens)
        self.assertIn("分词", tokens)
        # stopwords and punctuation never become tokens
        self.assertNotIn("的", tokens)
        self.assertNotIn("请", tokens)

    def test_single_cjk_char_and_cjk_chars(self):
        self.assertEqual(tokenize_query("桥"), ["桥"])
        chars = query_cjk_chars("冰美式咖啡")
        self.assertEqual(chars, ["冰", "美", "式", "咖", "啡"])

    def test_factors_are_bounded(self):
        self.assertEqual(length_factor(10), 1.0)
        self.assertGreaterEqual(length_factor(100000), 0.4)
        self.assertEqual(time_factor(None), 1.0)
        self.assertGreaterEqual(time_factor("2020-01-01T00:00:00Z"), 0.5)


class RankDocumentsTests(unittest.TestCase):
    def test_chinese_omission_query_ranks_coffee_doc(self):
        docs = [
            {"key": ("dsh", "coffee"), "title": "饮品偏好", "workspace": "",
             "body": "用户喜欢喝冰美式咖啡，常去公司楼下的星巴克。", "updatedAt": None},
            {"key": ("dsh", "bridge"), "title": "bridge", "workspace": "",
             "body": "会话记录读取优化方案", "updatedAt": None},
        ]
        ranked = rank_documents("我下午想喝点冰的咖啡", docs)
        self.assertEqual(ranked[0]["key"], ("dsh", "coffee"))
        self.assertIn("like", ranked[0]["channels"])
        self.assertEqual(ranked[0]["channels"]["like"]["rank"], 0)
        self.assertEqual(ranked[0]["ranking"][0]["channel"],
                         max(ranked[0]["channels"], key=lambda name: ranked[0]["channels"][name]["contribution"]))

    def test_latin_word_boundaries_avoid_false_positive(self):
        docs = [
            {"key": ("codebuddy", "tests"), "title": "tests", "workspace": "",
             "body": "Add deterministic fixture tests for pagination caps.", "updatedAt": None},
        ]
        self.assertEqual(rank_documents("definitely-absent-term", docs), [])

    def test_character_overlap_without_a_token_is_not_a_hit(self):
        # Sharing most CJK characters but none of the query's bigram tokens
        # must not create a hit via the like/single lanes (otherwise a JSON
        # scan and the token-based FTS5 candidates disagree).
        docs = [{"key": ("dsh", "chars"), "title": "", "workspace": "",
                 "body": "量 子 纠 缠 火 箭 发 动 机", "updatedAt": None}]
        self.assertEqual(rank_documents("量子纠缠火箭发动机", docs), [])

    def test_rrf_constant_and_empty_query(self):
        self.assertEqual(RRF_K, 60)
        self.assertEqual(rank_documents("", [{"key": ("a", "b"), "body": "x"}]), [])


class SearchEvalTests(unittest.TestCase):
    def test_new_ranking_beats_legacy_and_has_no_no_answer_fp(self):
        fixture = load_fixture()
        legacy = evaluate_fixture(mode="legacy", split="all")
        new = evaluate_fixture(mode="new", split="all")
        legacy_all = legacy["summary"]["all"]
        new_all = new["summary"]["all"]
        self.assertLess(legacy_all["recall@5"], new_all["recall@5"])
        self.assertEqual(new_all["recall@5"], 1.0)
        self.assertEqual(new_all["mrr@5"], 1.0)
        self.assertEqual(new_all["noAnswer"]["falsePositiveRate"], 0.0)
        self.assertEqual(new["summary"]["holdout"]["noAnswer"]["falsePositiveRate"], 0.0)
        self.assertGreater(new["summary"]["train"]["recall@5"], legacy["summary"]["train"]["recall@5"])
        self.assertGreater(new["summary"]["holdout"]["recall@5"], legacy["summary"]["holdout"]["recall@5"])

    def test_legacy_search_keeps_whitespace_and_semantics(self):
        fixture = load_fixture()
        docs = fixture["documents"]
        self.assertEqual(legacy_search(docs, "我下午想喝点冰的咖啡"), [])
        self.assertIn("codebuddy-deploy", legacy_search(docs, "staging bridge health checks"))

    def test_coverage_report_and_api_schema(self):
        fixture = load_fixture()
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            db = build_eval_db(fixture["documents"], tmp)
            report = evaluate(db, fixture, mode="new", split="all")
            self.assertIn("details", report)
            schema = api_schema(db.search_bodies("我下午想喝点冰的咖啡", limit=3))
            self.assertIn("terms", schema["topLevelKeys"])
            self.assertIn("queryTokens", schema["topLevelKeys"])
            self.assertIn("searchVersion", schema["topLevelKeys"])
            for key in ("score", "matches", "rankScore", "channels", "ranking", "snippets"):
                self.assertIn(key, schema["resultKeys"])
            coverage = coverage_report(tmp / "database")
            self.assertEqual(coverage["totalRecords"], len(fixture["documents"]))
            self.assertEqual(coverage["totalSearchableBodies"], len(fixture["documents"]))


class LegacyFieldsTests(unittest.TestCase):
    def _db(self, tmp: Path) -> LocalDatabase:
        root = tmp / "root"
        root.mkdir(parents=True, exist_ok=True)
        index = SessionIndex(root, tmp)
        db = LocalDatabase(tmp / "database", index)
        db.ensure_layout()
        rec = SessionRecord(agent="workbuddy", canonical_id="coffee",
                            title="Coffee", workspace="E:/notes",
                            updated_at="2026-12-18T08:00:00Z",
                            fidelity="full", body_available=True)
        index.put_record(rec)
        directory = db.agent_dir("workbuddy") / "sessions"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "coffee.json").write_text(json.dumps({
            "agent": "workbuddy", "canonicalSessionId": "coffee", "fidelity": "full",
            "events": [{"type": "message",
                        "text": "用户喜欢喝冰美式咖啡，常去公司楼下的星巴克。"}],
        }, ensure_ascii=False), encoding="utf-8")
        return db

    def test_legacy_fields_stay_old_semantics_with_new_fields_added(self):
        with tempfile.TemporaryDirectory() as raw:
            db = self._db(Path(raw))
            response = db.search_bodies("我下午想喝点冰的咖啡", limit=5)
            self.assertEqual(response["searchVersion"], 2)
            self.assertEqual(response["terms"], ["我下午想喝点冰的咖啡"])
            self.assertTrue(response["queryTokens"])
            self.assertEqual(response["returned"], 1)
            row = response["results"][0]
            # Legacy score/matches remain whitespace-term counts (zero here).
            self.assertEqual(row["score"], 0)
            self.assertEqual(row["matches"], {"我下午想喝点冰的咖啡": 0})
            self.assertGreater(row["rankScore"], 0)
            self.assertIn("like", row["channels"])
            self.assertTrue(row["ranking"])
            self.assertTrue(row["snippets"])


if __name__ == "__main__":
    unittest.main()
