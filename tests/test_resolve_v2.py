"""v2 backend fuzzy resolution: real DSH projection index + evidence tiers.

The first pass indexed titles from meta.json, but real DSH sessions have NO
meta.json -- the durable title lives in
    <DSH_HOME>/storages/session_projcache/sessions/<sessionId>.json
as record.rows.title.val / record.rows.titleInput.val.first.text, with the real
workspace in record.identity.cwd. These tests build that exact on-disk shape.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.server import (  # noqa: E402
    Bridge, decode_slug, normalize, score_field,
)

SID_CN = "2d003ccb-6df1-48f4-b186-1217a64e7a2b"
SID_PREFIXED = "session-a1a1a1a1-b2b2-c3c3-d4d4-e5e5e5e5e5e5"
SID_FIRST = "c3c3c3c3-d4d4-e5e5-f6f6-a7a7a7a7a7a7"
SID_BLANK = "d4d4d4d4-e5e5-f6f6-a7a7-b8b8b8b8b8b8"
SLUG_CN = "--E-orca-~65B0~5EFA~6587~4EF6~5939-c-a--"
CWD_CN = r"E:\orca\新建文件夹\c\a"


def make_real_session(dsh, slug, sid, *, title=None, first=None, cwd=None,
                      projection=True, meta_title=None):
    """Mirror the real DSH layout: zstd log + projection JSON, no meta.json."""
    sdir = dsh / "sessions" / slug / sid
    sdir.mkdir(parents=True)
    (sdir / "session.v4.jsonl.zstd").write_bytes(b"\x28\xb5\x2f\xfd" + b"log")
    if meta_title is not None:
        (sdir / "meta.json").write_text(
            json.dumps({"title": meta_title}, ensure_ascii=False), encoding="utf-8"
        )
    if projection:
        pdir = dsh / "storages" / "session_projcache" / "sessions"
        pdir.mkdir(parents=True, exist_ok=True)
        rows = {"title": {"ver": 1, "seq": 1, "val": title}}
        if first is not None:
            rows["titleInput"] = {
                "ver": 3, "seq": 1,
                "val": {"first": {"seq": 1, "text": first}, "count": 1, "lastSeq": 1},
            }
        record = {
            "identity": {"formatVersion": 4, "createdAt": 1796190156721,
                         "cwd": cwd if cwd is not None else ""},
            "rows": rows,
        }
        (pdir / f"{sid}.json").write_text(
            json.dumps({"version": 7, "record": record}, ensure_ascii=False),
            encoding="utf-8",
        )
    return sdir


class ResolveV2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dsh = root / "dsh"
        make_real_session(self.dsh, SLUG_CN, SID_CN,
                          title="dsh-tui 会话删除机制咨询",
                          first="只读咨询，不要修改文件，也不要执行删除。请直接回答：1）当前 dsh-tui 0.20.2 是否有内置删除命令",
                          cwd=CWD_CN)
        make_real_session(self.dsh, "--E-cc--", SID_PREFIXED,
                          title="Function bridge 跨 Agent 命令交换",
                          cwd=r"E:\cc")
        make_real_session(self.dsh, "--E-cc--", SID_FIRST,
                          title=None, first="Stage 1 plan creation for the Orca repository task",
                          cwd=r"E:\cc")
        make_real_session(self.dsh, "--E-cc--", SID_BLANK,
                          title=None, cwd=r"E:\cc")
        self.bridge = Bridge(root / "bridge", self.dsh, "tok")

    def tearDown(self):
        self.tmp.cleanup()

    # --- title source -------------------------------------------------------
    def test_projection_title_is_primary_source(self):
        rows = {r["sessionId"]: r for r in self.bridge.sessions()}
        self.assertEqual(rows[SID_CN]["title"], "dsh-tui 会话删除机制咨询")
        self.assertEqual(rows[SID_CN]["titleSource"], "projection_title")
        self.assertFalse((self.dsh / "sessions" / SLUG_CN / SID_CN / "meta.json").exists())

    def test_prefixed_session_id_finds_projection(self):
        rows = {r["sessionId"]: r for r in self.bridge.sessions()}
        self.assertEqual(rows[SID_PREFIXED]["titleSource"], "projection_title")

    def test_first_prompt_fallback_when_title_blank(self):
        rows = {r["sessionId"]: r for r in self.bridge.sessions()}
        self.assertEqual(rows[SID_FIRST]["titleSource"], "projection_first_prompt")
        self.assertTrue(rows[SID_FIRST]["title"].startswith("Stage 1 plan creation"))
        self.assertLessEqual(len(rows[SID_FIRST]["title"]), 61)

    def test_blank_session_has_null_title_but_display_title(self):
        rows = {r["sessionId"]: r for r in self.bridge.sessions()}
        self.assertIsNone(rows[SID_BLANK]["title"])
        self.assertEqual(rows[SID_BLANK]["titleSource"], "missing")
        self.assertEqual(rows[SID_BLANK]["displayTitle"], "untitled-d4d4d4d4")

    def test_metadata_cache_fallback_still_works(self):
        # v1 fixtures had no projection at all; compat must be preserved.
        make_real_session(self.dsh, "--legacy--", "e5e5e5e5-f6f6-a7a7-b8b8-c9c9c9c9c9c9",
                          projection=False, meta_title="legacy title from meta.json")
        rows = {r["sessionId"]: r for r in self.bridge.sessions()}
        self.assertEqual(rows["e5e5e5e5-f6f6-a7a7-b8b8-c9c9c9c9c9c9"]["title"],
                         "legacy title from meta.json")
        self.assertEqual(rows["e5e5e5e5-f6f6-a7a7-b8b8-c9c9c9c9c9c9"]["titleSource"],
                         "metadata_cache")

    # --- workspace / slug ---------------------------------------------------
    def test_cwd_is_the_real_workspace(self):
        rows = {r["sessionId"]: r for r in self.bridge.sessions()}
        self.assertEqual(rows[SID_CN]["workspace"], CWD_CN)
        self.assertEqual(rows[SID_CN]["cwd"], CWD_CN)

    def test_slug_hex_escape_is_decoded(self):
        self.assertIn("新建文件夹", decode_slug(SLUG_CN))
        rows = {r["sessionId"]: r for r in self.bridge.sessions()}
        self.assertIn("新建文件夹", rows[SID_CN]["slugDecoded"])

    def test_chinese_workspace_query_hits(self):
        result = self.bridge.resolve("新建文件夹", workspace=None)
        self.assertGreaterEqual(result["count"], 1)
        self.assertEqual(result["candidates"][0]["sessionId"], SID_CN)

    # --- fuzzy evidence tiers ----------------------------------------------
    def test_cjk_omitted_words_hit(self):
        # "删除咨询" is NOT a substring of "dsh-tui 会话删除机制咨询".
        result = self.bridge.resolve("删除咨询")
        ids = [c["sessionId"] for c in result["candidates"]]
        self.assertIn(SID_CN, ids)
        self.assertGreaterEqual(result["candidates"][0]["score"], 0.55)
        self.assertLess(result["candidates"][0]["score"], 0.78,
                        "fuzzy evidence must never outrank a literal hit")

    def test_cjk_noise_is_rejected(self):
        result = self.bridge.resolve("完全没有关系的中文词语")
        self.assertEqual(result["count"], 0)

    def test_cjk_chars_are_not_stitched_across_fields(self):
        # CJK evidence must stay inside ONE field, like the token tier.
        make_real_session(self.dsh, "--split--", "f6f6f6f6-a7a7-b8b8-c9c9-d0d0d0d0d0d0",
                          title="会话", cwd=r"E:\cc")
        result = self.bridge.resolve("会话删除机制咨询")
        for row in result["candidates"]:
            self.assertNotEqual(row["sessionId"], "f6f6f6f6-a7a7-b8b8-c9c9-d0d0d0d0d0d0")

    def test_latin_typo_hits(self):
        result = self.bridge.resolve("Functon bridge")
        ids = [c["sessionId"] for c in result["candidates"]]
        self.assertIn(SID_PREFIXED, ids)

    def test_typo_layer_not_shadowed_by_partial_token_coverage(self):
        # Regression for a real bug: "Stage 1 plan creaton" has 2/3 token
        # coverage; the old code returned 0.55 early, which becomes 0.5225
        # after the title weight and is dropped, hiding the stronger typo hit.
        result = self.bridge.resolve("Stage 1 plan creaton")
        ids = [c["sessionId"] for c in result["candidates"]]
        self.assertIn(SID_FIRST, ids)

    def test_noise_still_below_threshold(self):
        result = self.bridge.resolve("TRASH_RETENTION_DAYS")
        self.assertEqual(result["count"], 0)

    def test_bare_similarity_cannot_manufacture_candidate(self):
        self.assertLessEqual(score_field("xyzzy plugh", "dsh-tui 会话删除机制咨询"), 0.54)
        self.assertEqual(self.bridge.resolve("xyzzy plugh")["count"], 0)

    def test_resolve_audit_reports_title_source(self):
        # exercise the HTTP audit path through a direct _audit-compatible call
        result = self.bridge.resolve("删除机制咨询")
        self.assertEqual(result["reason"], "weighted_fields")
        self.assertEqual(result["candidates"][0]["titleSource"], "projection_title")

    # --- expectedTitle is no longer a placeholder ---------------------------
    def _req(self, expected):
        return {
            "version": 1, "id": "req-v2", "ts": "2026-12-09T00:00:00Z",
            "from": {"agent": "workbuddy"}, "auth": {"token": "tok"},
            "target": {"kind": "session", "sessionId": SID_CN, "expectedTitle": expected},
            "action": {"type": "status", "sessionId": SID_CN, "fields": ["title"]},
            "policy": {"idempotencyKey": "req-v2"}, "reply": {"mode": "sync"},
        }

    def test_expected_title_match_allows_delivery(self):
        status, result = self.bridge.process(self._req("dsh-tui 会话删除机制咨询"))
        self.assertEqual(status, "done")

    def test_expected_title_mismatch_is_conflict(self):
        status, result = self.bridge.process(self._req("毫不相干的标题"))
        self.assertEqual(status, "failed")
        self.assertEqual(result["error"], "conflict")


if __name__ == "__main__":
    unittest.main()
