"""Regression tests for backend fuzzy resolution.

The 2026-12-09 Orca screen probe showed a TUI screen is a rolling tail
(1/10 recall on session history) and that cross-field token stitching can
manufacture a false positive. These tests lock in the backend index that
replaces the screen as the routing source.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.server import Bridge, normalize, score_field  # noqa: E402

SID = "session-{}-{}-1111-1111-111111111111"


def make_session(dsh_home, slug, marker, title=None):
    sid = SID.format(marker * 8, marker * 4)
    path = dsh_home / "sessions" / slug / sid
    path.mkdir(parents=True)
    (path / "session.v4.jsonl.zstd").write_bytes(b"log")
    if title is not None:
        (path / "meta.json").write_text(
            json.dumps({"title": title}, ensure_ascii=False), encoding="utf-8"
        )
    return sid


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dsh = root / "dsh"
        self.sid_delete = make_session(self.dsh, "work--orca--c--a", "1", "dsh-tui 会话删除机制咨询")
        self.sid_delete_copy = make_session(self.dsh, "work--orca--c--a", "2", "dsh-tui 会话删除机制咨询（副本）")
        self.sid_function = make_session(self.dsh, "work--function", "3", "Function bridge 跨 Agent 命令交换")
        self.sid_no_meta = make_session(self.dsh, "work--function", "4", None)
        self.bridge = Bridge(root / "bridge", self.dsh, "tok")

    def tearDown(self):
        self.tmp.cleanup()

    def test_exact_session_id_is_unique_and_autoroutable(self):
        result = self.bridge.resolve("11111111")
        self.assertEqual(result["reason"], "session_id_exact")
        self.assertEqual(result["count"], 1)
        self.assertFalse(result["ambiguous"])
        self.assertEqual(result["candidates"][0]["score"], 1.0)
        self.assertEqual(result["candidates"][0]["matchReason"], "session_id_exact")

    def test_full_uuid_is_exact(self):
        result = self.bridge.resolve("session-33333333-3333-1111-1111-111111111111")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["candidates"][0]["sessionId"], self.sid_function)

    def test_title_fuzzy_match_comes_from_backend_metadata(self):
        result = self.bridge.resolve("删除机制咨询")
        self.assertGreaterEqual(result["count"], 2)
        self.assertTrue(result["ambiguous"], "two near-identical titles must require human choice")
        fields = {row["matchReason"].split(":")[0] for row in result["candidates"]}
        self.assertIn("title", fields)

    def test_literal_hit_scores_high(self):
        result = self.bridge.resolve("Function bridge")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["candidates"][0]["sessionId"], self.sid_function)
        self.assertGreaterEqual(result["candidates"][0]["score"], 0.85)

    def test_noise_below_threshold_is_rejected(self):
        # On the screen probe this scored 0.40 by sequence ratio and was noise.
        result = self.bridge.resolve("TRASH_RETENTION_DAYS")
        self.assertEqual(result["count"], 0)
        self.assertFalse(result["ambiguous"])

    def test_cross_field_token_stitching_does_not_false_positive(self):
        # Screen probe false positive: "session.delete.request" matched because
        # the three tokens were scattered across one long screen line. Here the
        # tokens are scattered across DIFFERENT indexed fields; nothing should hit.
        scattered = self.dsh / "sessions" / "delete" / SID.format("5" * 8, "5" * 4)
        scattered.mkdir(parents=True)
        (scattered / "session.v4.jsonl.zstd").write_bytes(b"log")
        (scattered / "meta.json").write_text(json.dumps({"title": "session"}), encoding="utf-8")
        result = self.bridge.resolve("session delete request")
        for row in result["candidates"]:
            self.assertNotEqual(row["sessionId"], scattered.name,
                                "tokens must not be stitched across fields")

    def test_no_backend_match_means_no_candidate(self):
        result = self.bridge.resolve("session.delete.request")
        # No indexed field contains these tokens, so nothing is manufactured;
        # a single-field literal is the only way to pass, not a cross-field sum.
        self.assertEqual(result["count"], 0)

    def test_workspace_filter(self):
        result = self.bridge.resolve("function", workspace="function")
        self.assertGreaterEqual(result["count"], 1)
        for row in result["candidates"]:
            self.assertIn("function", normalize(row["slug"]))

    def test_empty_query(self):
        result = self.bridge.resolve("   ")
        self.assertEqual(result["reason"], "empty_query")
        self.assertEqual(result["count"], 0)

    def test_normalize_folds_fullwidth_and_path(self):
        self.assertEqual(normalize("Ｅ:\\工作区"), "e:/工作区")
        self.assertEqual(normalize("│  Human─Approved │"), "human approved")
        self.assertGreater(score_field("Ｆｕｎｃｔｉｏｎ", "Function bridge"), 0.9)

    def test_limit_controls_returned_not_count(self):
        result = self.bridge.resolve("dsh-tui", limit=1)
        self.assertGreaterEqual(result["count"], 2)
        self.assertEqual(result["returned"], 1)

    def test_screen_tail_cannot_index_history_regression(self):
        # Simulated rolling screen: only the last frame is visible, historical
        # titles have scrolled away. The backend metadata index must still find them.
        screen_tail = "│ localhost HTTP > fs.watch inbox > Named Pipe │\n│ 142k/1.0M 14.2% │"
        self.assertLess(score_field("删除机制咨询", screen_tail), 0.55)
        result = self.bridge.resolve("删除机制咨询")
        self.assertGreaterEqual(result["count"], 2)

    def test_missing_metadata_keeps_session_indexed_with_null_title(self):
        rows = {row["sessionId"]: row for row in self.bridge.sessions()}
        self.assertIsNone(rows[self.sid_no_meta]["title"])
        self.assertEqual(len(rows), 4)


if __name__ == "__main__":
    unittest.main()
