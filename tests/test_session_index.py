import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.session_index import (  # noqa: E402
    FIDELITIES, SUPPORTED_SCOPES, JsonProfile, SessionIndex, SessionPart,
    SessionRecord, aliases, canonical_id, enumerate_dsh, enumerate_json_profile,
    fidelity_rank, id_matches,
)


UUID = "11111111-1111-1111-1111-111111111111"
UUID2 = "22222222-2222-2222-2222-222222222222"


class IdentityTests(unittest.TestCase):
    def test_canonical_and_aliases(self):
        self.assertEqual(canonical_id("dsh", "session-" + UUID.upper()), UUID)
        self.assertIn("session-" + UUID, aliases("dsh", UUID))
        self.assertNotIn("session-" + UUID, aliases("workbuddy", UUID))

    def test_per_agent_id_regex(self):
        self.assertTrue(id_matches("dsh", "session-" + UUID))
        self.assertTrue(id_matches("trae", "a" * 24))
        self.assertFalse(id_matches("trae", UUID))
        self.assertFalse(id_matches("dsh", "not-a-uuid"))

    def test_fidelity_rank_and_scopes(self):
        self.assertEqual(fidelity_rank("full"), 3)
        self.assertEqual(fidelity_rank("none"), 0)
        self.assertIn("raw", SUPPORTED_SCOPES["full"])
        self.assertNotIn("messages", SUPPORTED_SCOPES["turn-summary"])
        self.assertTrue(set(FIDELITIES) <= {"full", "turn-summary", "metadata", "none"})


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write_jsonl(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

    def test_workbuddy_head_scan_finds_cwd_and_title(self):
        # First line is meta without cwd (the 6/14 drift case); title lives in ai-title.
        self._write_jsonl(
            self.home / ".workbuddy/projects/proj/a.jsonl",
            [
                {"type": "session-meta", "sessionId": UUID, "meta": {"k": "v"}},
                {"type": "message", "sessionId": UUID, "cwd": "E:\\work\\proj",
                 "timestamp": 1700000000000, "role": "user", "content": [{"type": "text", "text": "hi"}]},
                {"type": "ai-title", "sessionId": UUID, "aiTitle": "修复编译失败", "cwd": "E:\\work\\proj"},
            ],
        )
        prof = JsonProfile(agent="workbuddy", glob="projects/*/*.jsonl")
        rows = enumerate_json_profile(self.home, prof)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].canonical_id, UUID)
        self.assertEqual(rows[0].workspace, "E:\\work\\proj")
        self.assertEqual(rows[0].title, "修复编译失败")
        self.assertEqual(rows[0].fidelity, "full")

    def test_trae_daily_snapshots_dedupe_to_one_session(self):
        base = self.home / ".trae-cn/memory/projects/-e-proj--p2-abc/20261213"
        for day, intent in (("20261213", "第一天"), ("20261214", "第二天")):
            d = self.home / ".trae-cn/memory/projects/-e-proj--p2-abc" / day
            self._write_jsonl(
                d / f"session_memory_{'a' * 24}.jsonl",
                [{"intent": intent, "actions": ["x"], "outcome": "ok",
                  "message_summary_time": 1700000000000, "message_id": "m1"}],
            )
        prof = JsonProfile(agent="trae", glob="memory/projects/**/session_memory_*.jsonl",
                           fidelity="turn-summary", summary_only=True)
        rows = enumerate_json_profile(self.home, prof)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].fidelity, "turn-summary")
        self.assertEqual(rows[0].summarized_turns, 2)
        self.assertIsNone(rows[0].message_count)  # summaries are not messages
        self.assertEqual(len(rows[0].parts), 2)

    def test_subagent_is_part_not_session(self):
        # Real layout: projects/<slug>/<sid>.jsonl + projects/<slug>/<sid>/subagents/
        self._write_jsonl(
            self.home / f".workbuddy/projects/proj/{UUID}.jsonl",
            [{"type": "message", "sessionId": UUID, "cwd": "E:\\p", "timestamp": 1}],
        )
        self._write_jsonl(
            self.home / f".workbuddy/projects/proj/{UUID}/subagents/agent-1.jsonl",
            [{"type": "message", "sessionId": UUID, "cwd": "E:\\p", "timestamp": 2}],
        )
        rows = enumerate_json_profile(self.home, JsonProfile("workbuddy", "projects/*/*.jsonl"))
        self.assertEqual(len(rows), 1)
        self.assertEqual([p.role for p in rows[0].parts], ["primary", "subagent"])

    def test_zero_byte_is_metadata_unreadable(self):
        path = self.home / f".codebuddy/projects/proj/{UUID2}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"")
        rows = enumerate_json_profile(self.home, JsonProfile("codebuddy", "projects/*/*.jsonl"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].fidelity, "metadata")
        self.assertEqual(rows[0].state, "unreadable")
        self.assertFalse(rows[0].body_available)

    def test_dsh_projection_only_vs_with_log(self):
        proj = self.home / ".dsh/storages/session_projcache/sessions"
        proj.mkdir(parents=True)
        for sid, with_log in ((UUID, True), (UUID2, False)):
            (proj / f"{sid}.json").write_text(json.dumps({
                "record": {
                    "identity": {"createdAt": 1700000000000},
                    "rows": {
                        "title": {"val": "标题" + sid[:4]},
                        "workingDirectory": {"val": "E:\\cc"},
                    },
                }
            }), encoding="utf-8")
            if with_log:
                d = self.home / f".dsh/sessions/--cc--/{sid}"
                d.mkdir(parents=True)
                (d / "session.v4.jsonl.zstd").write_bytes(b"fake")
        rows = enumerate_dsh(self.home)
        self.assertEqual(len(rows), 2)
        by_id = {r.canonical_id: r for r in rows}
        self.assertEqual(by_id[UUID].fidelity, "full")
        self.assertEqual(by_id[UUID2].fidelity, "metadata")
        self.assertEqual(by_id[UUID2].state, "unreadable")

    def test_dsh_blank_draft_projections_are_skipped(self):
        proj = self.home / ".dsh/storages/session_projcache/sessions"
        proj.mkdir(parents=True)
        blank = {"record": {"identity": {"createdAt": 1700000000000},
                            "rows": {"title": {"val": None},
                                     "titleInput": {"val": {"first": None, "count": 0}},
                                     "sessionListMetadata": {"val": {"blank": True, "lastPromptAt": None}}}}}
        real = {"record": {"identity": {"createdAt": 1700000000000},
                           "rows": {"title": {"val": "真实会话"},
                                    "sessionListMetadata": {"val": {"blank": False, "lastPromptAt": 1700000000000}}}}}
        for sid, payload in ((UUID, blank), (UUID2, real)):
            (proj / f"{sid}.json").write_text(json.dumps(payload), encoding="utf-8")
        # A never-started draft keeps a projection (and maybe an empty log),
        # but DSH does not consider it a session.
        d = self.home / f".dsh/sessions/--cc--/{UUID}"
        d.mkdir(parents=True)
        (d / "session.v4.jsonl.zstd").write_bytes(b"fake")
        rows = enumerate_dsh(self.home)
        self.assertEqual([r.canonical_id for r in rows], [UUID2])
        self.assertEqual(rows[0].title, "真实会话")
        self.assertEqual(rows[0].fidelity, "metadata")
        self.assertEqual(rows[0].state, "unreadable")

    def test_dsh_never_decompresses_during_scan(self):
        # A valid-looking projection pointing at a log that is NOT real zstd:
        # enumeration must not try to decompress it.
        proj = self.home / ".dsh/storages/session_projcache/sessions"
        proj.mkdir(parents=True)
        (proj / f"{UUID}.json").write_text(json.dumps({
            "record": {"identity": {}, "rows": {"title": {"val": "x"}}}
        }), encoding="utf-8")
        d = self.home / f".dsh/sessions/--cc--/{UUID}"
        d.mkdir(parents=True)
        (d / "session.v4.jsonl.zstd").write_bytes(b"not-zstd-at-all")
        rows = enumerate_dsh(self.home)  # must not raise
        self.assertEqual(rows[0].fidelity, "full")


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed(self, sid, agent="workbuddy"):
        path = self.home / f".workbuddy/projects/proj/{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join([
            json.dumps({"type": "message", "sessionId": sid, "cwd": "E:\\p",
                        "timestamp": 1700000000000 + i, "role": "user",
                        "content": [{"type": "text", "text": f"msg{i}"}]})
            for i in range(3)
        ]) + "\n", encoding="utf-8")
        return path

    def test_snapshot_roundtrip_and_incremental_unchanged(self):
        self._seed(UUID)
        idx = SessionIndex(self.home / "bridge", self.home)
        first = idx.refresh(agents=["workbuddy"])
        self.assertEqual(first["added"], 1)
        idx.save()
        reloaded = SessionIndex(self.home / "bridge", self.home)
        reloaded.load()
        self.assertEqual(len(reloaded.records), 1)
        second = reloaded.refresh(agents=["workbuddy"])
        self.assertEqual(second["unchanged"], 1)
        self.assertEqual(second["updated"], 0)

    def test_tombstone_when_file_disappears(self):
        path = self._seed(UUID)
        idx = SessionIndex(self.home / "bridge", self.home)
        idx.refresh(agents=["workbuddy"])
        self.assertEqual(len(idx.records), 1)
        path.unlink()
        stats = idx.refresh(agents=["workbuddy"])
        self.assertEqual(stats["tombstoned"], 1)
        self.assertEqual(len(idx.records), 0)
        self.assertIn(("workbuddy", UUID), idx._tombstones)

    def test_query_and_alias_lookup(self):
        self._seed(UUID)
        idx = SessionIndex(self.home / "bridge", self.home)
        idx.refresh(agents=["workbuddy"])
        self.assertEqual(len(idx.query(agent="workbuddy")), 1)
        self.assertEqual(len(idx.query(agent="dsh")), 0)
        rec = idx.records[("workbuddy", UUID)]
        self.assertIs(idx.get("workbuddy", UUID), rec)

    def test_max_scan_cap_does_not_affect_index(self):
        # The index only stores metadata; a 1 MB log still yields one record.
        path = self._seed(UUID)
        with path.open("a", encoding="utf-8") as h:
            h.write(json.dumps({"type": "message", "sessionId": UUID, "cwd": "E:\\p",
                                "timestamp": 1, "content": [{"type": "text", "text": "x" * 100000}]}) + "\n")
        idx = SessionIndex(self.home / "bridge", self.home)
        idx.refresh(agents=["workbuddy"])
        idx.save()
        self.assertEqual(len(idx.records), 1)
        # Index stores metadata only, never message text: snapshot stays tiny.
        self.assertLess(idx.path.stat().st_size, 2048)


if __name__ == "__main__":
    unittest.main()
