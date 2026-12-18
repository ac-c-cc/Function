"""Tests for the 2026-12-18 hardening: staleness, search, redaction,
per-agent tokens, DSH text cache, Orca adapter, log rotation, cloud errors."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.local_db import (  # noqa: E402
    LocalDatabase, collect_dsh_events, normalise_event, rotate_log_if_needed,
)
from function_bridge.redact import redact_event, redact_text  # noqa: E402
from function_bridge.server import Bridge  # noqa: E402
from function_bridge.session_index import (  # noqa: E402
    SessionIndex, SessionRecord, enumerate_orca,
)
from function_bridge.trae_cloud import CloudError, _get_json  # noqa: E402

UUID = "22222222-2222-2222-2222-222222222222"


def _iso(offset_hours: float = 0.0) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=offset_hours)).isoformat().replace("+00:00", "Z")


class RedactTests(unittest.TestCase):
    def test_masks_common_secret_shapes(self):
        raw = (
            "Authorization: Bearer abcdef1234567890\n"
            "api_key=sk-ABCDEFGHIJKLMNOP\n"
            "token: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345\n"
            "password: hunter2-secret\n"
            "normal sentence about bridge search"
        )
        text, count = redact_text(raw)
        self.assertGreater(count, 0)
        for secret in ("abcdef1234567890", "ABCDEFGHIJKLMNOP", "ghp_", "hunter2-secret"):
            self.assertNotIn(secret, text)
        self.assertIn("normal sentence about bridge search", text)

    def test_masks_json_quoted_credentials(self):
        raw = '{"password": "hunter2-secret", "api_key": "sk-ABCDEFGHIJKLMNOP", "ok": true}'
        text, count = redact_text(raw)
        self.assertGreater(count, 0)
        self.assertNotIn("hunter2-secret", text)
        self.assertNotIn("sk-ABCDEFGHIJKLMNOP", text)
        self.assertIn('"ok": true', text)

    def test_redact_event_handles_summary_and_messages(self):
        event = {
            "agent": "trae", "type": "summary", "intent": "use sk-SECRETSECRETSECRET",
            "actions": ["password=verysecret"], "outcome": "ok", "learnings": ["fine"],
            "text": "Authorization: Bearer zzzzzzzzzzzz",
        }
        out, count = redact_event(event)
        self.assertGreater(count, 0)
        self.assertNotIn("SECRETSECRETSECRET", json.dumps(out))
        self.assertNotIn("verysecret", json.dumps(out))
        self.assertNotIn("zzzzzzzzzzzz", json.dumps(out))
        self.assertEqual(event["actions"], ["password=verysecret"])  # original untouched


class StalenessTests(unittest.TestCase):
    def _db(self, tmp: Path) -> LocalDatabase:
        root = tmp / "root"
        root.mkdir(parents=True, exist_ok=True)
        index = SessionIndex(root, tmp)
        return LocalDatabase(tmp / "database", index, stale_after=3600.0)

    def test_stale_and_fresh_from_manifest(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            db = self._db(tmp)
            db.root.mkdir(parents=True, exist_ok=True)
            (db.root / "manifest.json").write_text(
                json.dumps({"lastIngestAt": _iso(-2.0), "ingestCount": 1}), encoding="utf-8")
            fresh = db.staleness()
            self.assertTrue(fresh["stale"])
            self.assertIn("old", fresh["staleHint"])
            self.assertIsNotNone(fresh["lastIngestAt"])
            (db.root / "manifest.json").write_text(
                json.dumps({"lastIngestAt": _iso(0.0), "ingestCount": 1}), encoding="utf-8")
            fresh = db.staleness()
            self.assertFalse(fresh["stale"])
            self.assertEqual(fresh["staleHint"], "fresh")
            status = db.status()
            self.assertFalse(status["stale"])
            self.assertEqual(status["staleAfterSec"], 3600.0)
            self.assertIn("agentsDetail", status)

    def test_no_ingest_is_stale(self):
        with tempfile.TemporaryDirectory() as raw:
            db = self._db(Path(raw))
            self.assertTrue(db.staleness()["stale"])
            self.assertIn("no ingest", db.staleness()["staleHint"])


class SearchTests(unittest.TestCase):
    def _fixture(self, tmp: Path) -> LocalDatabase:
        root = tmp / "root"
        root.mkdir(parents=True, exist_ok=True)
        index = SessionIndex(root, tmp)
        db = LocalDatabase(tmp / "database", index)
        db.ensure_layout()
        # index metadata for a nicer title
        rec = SessionRecord(agent="trae", canonical_id="a" * 24, title="Bridge planning",
                            workspace="E:/cc", fidelity="turn-summary", body_available=True)
        index.put_record(rec)
        (db.agent_dir("trae") / "sessions").mkdir(parents=True, exist_ok=True)
        (db.session_path("trae", "a" * 24)).write_text(json.dumps({
            "agent": "trae", "canonicalSessionId": "a" * 24, "fidelity": "turn-summary",
            "cachedAt": _iso(), "events": [
                {"type": "summary", "intent": "discuss bridge search", "outcome": "ok"},
            ]}), encoding="utf-8")
        (db.agent_dir("dsh") / "sessions").mkdir(parents=True, exist_ok=True)
        (db.session_path("dsh", UUID)).write_text(json.dumps({
            "agent": "dsh", "canonicalSessionId": UUID, "kind": "dsh-text-events",
            "fidelity": "full", "cachedAt": _iso(), "events": [
                {"agent": "dsh", "type": "user/message", "text": "parse the Bridge logs please"},
                {"agent": "dsh", "type": "assistant/message", "text": "unrelated content"},
            ]}), encoding="utf-8")
        # empty bodies count
        (db.agent_dir("workbuddy") / "sessions").mkdir(parents=True, exist_ok=True)
        (db.agent_dir("workbuddy") / "sessions" / "empty.json").write_text(
            json.dumps({"agent": "workbuddy", "canonicalSessionId": "b" * 8, "events": []}),
            encoding="utf-8")
        return db

    def test_search_all_agents_and_filter(self):
        with tempfile.TemporaryDirectory() as raw:
            db = self._fixture(Path(raw))
            result = db.search_bodies("bridge", limit=10)
            ids = [r["sessionId"] for r in result["results"]]
            self.assertIn(UUID, ids)
            self.assertIn("a" * 24, ids)
            self.assertEqual(result["sessionsWithoutBody"], 1)
            self.assertGreaterEqual(result["scannedSessions"], 2)
            trae_hit = next(r for r in result["results"] if r["sessionId"] == "a" * 24)
            self.assertEqual(trae_hit["title"], "Bridge planning")
            self.assertTrue(trae_hit["snippets"])
            only_dsh = db.search_bodies("bridge", agents=["dsh"], limit=10)
            self.assertEqual([r["sessionId"] for r in only_dsh["results"]], [UUID])
            none = db.search_bodies("definitely-absent-term", limit=10)
            self.assertEqual(none["returned"], 0)
            self.assertEqual(db.search_bodies("", limit=10)["returned"], 0)


class ScopeTests(unittest.TestCase):
    def _bridge(self, tmp: Path) -> Bridge:
        root = tmp / "root"
        return Bridge(root, tmp / ".dsh", "full-token", agent_tokens={"trae": "trae-token"},
                      read_only_token="read-token")

    def test_scope_for_token(self):
        with tempfile.TemporaryDirectory() as raw:
            bridge = self._bridge(Path(raw))
            self.assertEqual(bridge.scope_for_token("full-token")["level"], "full")
            self.assertEqual(bridge.scope_for_token("read-token")["level"], "readonly")
            scoped = bridge.scope_for_token("trae-token")
            self.assertEqual(scoped["level"], "agent")
            self.assertEqual(scoped["agent"], "trae")
            self.assertEqual(set(scoped["agents"]), {"trae"})
            self.assertIsNone(bridge.scope_for_token("wrong"))
            self.assertIsNone(bridge.scope_for_token(None))

    def test_scoped_agent_cannot_read_another_agent(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            bridge = self._bridge(tmp)
            bridge.index = SessionIndex(tmp / "root", tmp)
            req = {
                "id": "req-1", "ts": _iso(), "from": {"agent": "workbuddy"},
                "auth": {"token": "trae-token"}, "agent": "dsh",
                "target": {"kind": "session", "sessionId": "session-" + UUID},
                "action": {"type": "read", "scope": "messages"},
                "policy": {"idempotencyKey": "k"},
            }
            status, result = bridge.process(req)
            self.assertEqual(status, "failed")
            self.assertEqual(result["error"], "agent_not_allowed")


class OrcaAdapterTests(unittest.TestCase):
    def _make_db(self, home: Path) -> Path:
        db_dir = home / "AppData" / "Roaming" / "Orca"
        db_dir.mkdir(parents=True, exist_ok=True)
        db_path = db_dir / "agent-session-domain.db"
        con = sqlite3.connect(db_path)
        con.execute("CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT)")
        record = {
            "schemaVersion": 2, "sessionId": UUID, "provider": "claude",
            "location": {"workspaceId": "ws-1::E:/orca/project"},
            "conversationName": "Orca test session", "createdAt": 1796194120254,
            "updatedAt": 1796194120254,
        }
        con.execute("INSERT INTO agent_session_records VALUES (?, ?)", (UUID, json.dumps(record)))
        con.commit()
        con.close()
        return db_path

    def test_enumerate_orca_metadata_only(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            self._make_db(home)
            rows = enumerate_orca(home)
            self.assertEqual(len(rows), 1)
            rec = rows[0]
            self.assertEqual(rec.agent, "orca")
            self.assertEqual(rec.canonical_id, UUID)
            self.assertEqual(rec.title, "Orca test session")
            self.assertEqual(rec.workspace, "E:/orca/project")
            self.assertEqual(rec.fidelity, "metadata")
            self.assertEqual(rec.supported_scopes, ["metadata"])
            self.assertFalse(rec.body_available)

    def test_missing_orca_db_returns_empty(self):
        with tempfile.TemporaryDirectory() as raw:
            self.assertEqual(enumerate_orca(Path(raw)), [])


class DshCollectTests(unittest.TestCase):
    def test_collect_text_events_only(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "session.v4.jsonl.zstd"
            rows = [
                {"type": "user/message", "seq": 1, "time": 100,
                 "data": {"content": [{"type": "text", "text": "hello DSH search"}]}},
                {"type": "assistant/message", "seq": 2, "time": 101,
                 "data": {"message": {"content": [{"type": "text", "text": "done"}]}}},
                {"type": "step/start", "seq": 3, "time": 102, "data": {"turn": 1}},
            ]
            path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            rec = SessionRecord(agent="dsh", canonical_id=UUID, fidelity="full",
                                body_available=True, primary_location=str(path))
            events, scanned, partial, truncated = collect_dsh_events(rec, max_events=100)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["text"], "hello DSH search")
            self.assertEqual(events[1]["text"], "done")
            self.assertTrue(all(e["agent"] == "dsh" for e in events))
            self.assertIsNone(truncated)
            self.assertGreater(scanned, 0)
            events2, _, _, _ = collect_dsh_events(rec, max_events=1)
            self.assertEqual(len(events2), 2)  # caller sees len > limit and skips caching


class DshIngestCacheTests(unittest.TestCase):
    def test_ingest_caches_dsh_text_events_and_search_finds_them(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            dsh = home / ".dsh"
            proj = dsh / "storages" / "session_projcache" / "sessions"
            proj.mkdir(parents=True, exist_ok=True)
            log_dir = dsh / "sessions" / "slug" / UUID
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "session.v4.jsonl.zstd").write_text(json.dumps({
                "type": "user/message", "seq": 1, "time": 100,
                "data": {"content": [{"type": "text", "text": "unique dsh cache needle"}]},
            }) + "\n", encoding="utf-8")
            (proj / (UUID + ".json")).write_text(json.dumps({
                "record": {"rows": {"title": {"val": "DSH Cache Test"},
                                    "workspace": {"val": "E:/cc"}},
                           "identity": {"createdAt": 1000}}}), encoding="utf-8")
            index = SessionIndex(home / "root", home)
            db = LocalDatabase(home / "database", index)
            db.ensure_layout()
            stats = db.ingest(reason="manual")
            self.assertGreaterEqual(stats["bodyCached"], 1)
            cached_path = db.session_path("dsh", UUID)
            self.assertTrue(cached_path.is_file())
            doc = json.loads(cached_path.read_text(encoding="utf-8"))
            self.assertEqual(doc.get("kind"), "dsh-text-events")
            self.assertEqual(len(doc["events"]), 1)
            found = db.search_bodies("needle", agents=["dsh"], limit=5)
            self.assertEqual([r["sessionId"] for r in found["results"]], [UUID])


class LogRotationTests(unittest.TestCase):
    def test_rotate_keeps_backups(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "audit.jsonl"
            path.write_text("a" * 100, encoding="utf-8")
            self.assertTrue(rotate_log_if_needed(path, max_bytes=50, backups=2))
            self.assertFalse(path.exists())
            self.assertTrue((Path(raw) / "audit.jsonl.1").is_file())
            path.write_text("b" * 100, encoding="utf-8")
            self.assertTrue(rotate_log_if_needed(path, max_bytes=50, backups=2))
            self.assertEqual((Path(raw) / "audit.jsonl.2").read_text(encoding="utf-8"), "a" * 100)
            self.assertEqual((Path(raw) / "audit.jsonl.1").read_text(encoding="utf-8"), "b" * 100)
            path.write_text("small", encoding="utf-8")
            self.assertFalse(rotate_log_if_needed(path, max_bytes=50, backups=2))


class CloudErrorTests(unittest.TestCase):
    def test_http_401_is_token_expired(self):
        err = urllib.error.HTTPError("http://x", 401, "unauthorized", {}, None)
        with mock.patch.object(urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(CloudError) as ctx:
                _get_json("http://x", "token", 1.0)
            self.assertEqual(ctx.exception.code, "token_expired")

    def test_network_is_network(self):
        with mock.patch.object(urllib.request, "urlopen", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(CloudError) as ctx:
                _get_json("http://x", "token", 1.0)
            self.assertEqual(ctx.exception.code, "network")

    def test_retries_429_then_succeeds(self):
        error = urllib.error.HTTPError("http://x", 429, "busy", {"Retry-After": "0"},
                                       io.BytesIO(b"busy"))

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"code": 0, "data": []}).encode()

        with mock.patch.object(urllib.request, "urlopen",
                               side_effect=[error, Resp()]) as urlopen, \
                mock.patch("time.sleep") as sleep:
            doc = _get_json("http://x", "token", 1.0)
        self.assertEqual(doc["code"], 0)
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once()

    def test_api_code_401_is_token_expired(self):
        class Resp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return json.dumps({"code": 401, "message": "token expired"}).encode()
        with mock.patch.object(urllib.request, "urlopen", return_value=Resp()):
            with self.assertRaises(CloudError) as ctx:
                _get_json("http://x", "token", 1.0)
            self.assertEqual(ctx.exception.code, "token_expired")


class NormaliseEventTests(unittest.TestCase):
    def test_workbuddy_input_and_output_text_parts(self):
        row = {"id": "m1", "role": "assistant", "timestamp": 1, "content": [
            {"type": "output_text", "text": "最终答复"},
            {"type": "input_text", "text": "用户输入"},
            {"type": "image_blob_ref", "text": "ignored"},
        ]}
        event = normalise_event("workbuddy", row)
        self.assertEqual(event["text"], "最终答复\n用户输入")
        self.assertEqual(normalise_event("workbuddy", {"role": "user", "content": "纯文本"})["text"],
                         "纯文本")


if __name__ == "__main__":
    unittest.main()
