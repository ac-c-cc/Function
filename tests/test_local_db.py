"""Tests for the classified folder database and launch-triggered ingest."""

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge import local_db  # noqa: E402
from function_bridge.local_db import (  # noqa: E402
    AgentLaunchWatcher, LocalDatabase, collect_events, collect_tail_events,
    normalise_event,
)
from function_bridge.server import Bridge  # noqa: E402
from function_bridge.session_index import AGENT_IDS, SessionIndex  # noqa: E402

UUID = "11111111-1111-1111-1111-111111111111"


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.dbroot = self.home / "database"
        self.index = SessionIndex(self.home / "bridge", self.home)
        self.db = LocalDatabase(self.dbroot, self.index)
        self.db.ensure_layout()
        self._seed(UUID, "第一条")

    def tearDown(self):
        self.tmp.cleanup()

    def _seed(self, sid, text="hi", n=3):
        path = self.home / f".workbuddy/projects/proj/{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps({
            "type": "message", "sessionId": sid, "cwd": "E:\\p",
            "timestamp": 1700000000000 + i, "role": "user",
            "content": [{"type": "text", "text": f"{text}-{i}"}],
        }, ensure_ascii=False) for i in range(n)) + "\n", encoding="utf-8")
        return path

    # ---- layout / classification ------------------------------------------

    def test_layout_is_one_directory_per_agent(self):
        for agent in AGENT_IDS:
            self.assertTrue((self.dbroot / agent / "sessions").is_dir(), agent)
        status = self.db.status()
        self.assertEqual(status["classification"], "by-agent-directory")
        self.assertEqual(set(status["agents"]), set(AGENT_IDS))

    def test_ingest_writes_classified_meta_and_manifest(self):
        stats = self.db.ingest(reason="manual")
        self.assertEqual(stats["added"], 1)
        self.assertEqual(stats["bodyCached"], 1)
        doc = json.loads((self.dbroot / "workbuddy" / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["agent"], "workbuddy")
        self.assertEqual(doc["count"], 1)
        self.assertEqual(doc["records"][0]["canonicalSessionId"], UUID)
        # Other agents keep their own (empty) meta.json -- classification holds.
        self.assertEqual(json.loads((self.dbroot / "dsh" / "meta.json").read_text(
            encoding="utf-8"))["count"], 0)
        manifest = json.loads((self.dbroot / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["agents"]["workbuddy"], 1)
        self.assertEqual(manifest["totalRecords"], 1)
        self.assertEqual(manifest["bodyCachePolicy"], "ndjson-and-dsh-text-events")
        self.assertEqual(len((self.dbroot / "ingest-log.jsonl").read_text(
            encoding="utf-8").strip().splitlines()), 1)

    def test_load_into_index_restores_records_and_fingerprints(self):
        self.db.ingest(reason="manual")
        fresh = SessionIndex(self.home / "bridge2", self.home)
        fresh_db = LocalDatabase(self.dbroot, fresh)
        self.assertTrue(fresh_db.load_into_index())
        self.assertEqual(len(fresh.records), 1)
        stats = fresh.refresh(agents=["workbuddy"])
        self.assertEqual(stats["unchanged"], 1)  # fingerprints restored

    # ---- access prefers the database ---------------------------------------

    def test_cached_hit_is_pure_and_stale_source_does_not_change_it(self):
        self.db.ingest(reason="manual")
        cached = self.db.read_cached("workbuddy", UUID)
        self.assertIsNotNone(cached)
        self.assertEqual(len(cached["events"]), 3)
        # Mutating the source must NOT change the cached answer (no source stat).
        self._seed(UUID, "被改写")
        again = self.db.read_cached("workbuddy", UUID)
        self.assertEqual(again["events"][0]["text"], "第一条-0")

    def test_update_on_access_writes_cache_and_agent_meta(self):
        self.db.ingest(reason="manual")
        self.db.session_path("workbuddy", UUID).unlink()
        self.assertIsNone(self.db.read_cached("workbuddy", UUID))
        rec = self.index.get("workbuddy", UUID)
        events, scanned, partial, truncated = collect_events(rec)
        self.assertTrue(self.db.update_on_access("workbuddy", rec, events,
                                                 scanned=scanned, partial=partial,
                                                 truncated=truncated))
        doc = self.db.read_cached("workbuddy", UUID)
        self.assertEqual(doc["cachedBy"], "on-access")
        self.assertEqual(len(doc["events"]), 3)
        self.assertEqual(json.loads((self.dbroot / "workbuddy" / "meta.json").read_text(
            encoding="utf-8"))["count"], 1)
        self.assertEqual(self.db.pending_count(), 0)
        self.assertIn("on-access", (self.dbroot / "ingest-log.jsonl").read_text(
            encoding="utf-8"))

    def test_update_on_access_discovers_new_session_immediately(self):
        self.db.ingest(reason="manual")
        new_id = "22222222-2222-2222-2222-222222222222"
        self._seed(new_id, "新会话")
        rec = self.index.get("workbuddy", UUID)
        events, scanned, partial, truncated = collect_events(rec)
        self.db.update_on_access("workbuddy", rec, events, scanned=scanned,
                                 partial=partial, truncated=truncated)
        doc = json.loads((self.dbroot / "workbuddy" / "meta.json").read_text(
            encoding="utf-8"))
        self.assertIn(new_id, [r["canonicalSessionId"] for r in doc["records"]])

    def test_partial_or_oversized_body_is_not_cached(self):
        rec = self.index.get("workbuddy", UUID)
        self.assertIsNone(rec)  # index not yet refreshed
        self.index.refresh(agents=["workbuddy"])
        rec = self.index.get("workbuddy", UUID)
        ok = self.db.update_on_access("workbuddy", rec, [], partial=True)
        self.assertFalse(ok)
        self.assertEqual(self.db.pending_count(), 1)
        self.assertIsNone(self.db.read_cached("workbuddy", UUID))
        small = LocalDatabase(self.dbroot, self.index, cache_max_events=1)
        self.assertFalse(small.update_on_access("workbuddy", rec, [{}, {}]))
        self.assertIsNone(small.read_cached("workbuddy", UUID))

    def test_prune_removes_cache_of_deleted_session(self):
        self.db.ingest(reason="manual")
        self.assertTrue(self.db.session_path("workbuddy", UUID).is_file())
        (self.home / f".workbuddy/projects/proj/{UUID}.jsonl").unlink()
        self.db.ingest(reason="manual")
        self.assertFalse(self.db.session_path("workbuddy", UUID).exists())
        self.assertEqual(json.loads((self.dbroot / "workbuddy" / "meta.json").read_text(
            encoding="utf-8"))["count"], 0)

    # ---- launch trigger ----------------------------------------------------

    def test_launch_watcher_triggers_on_new_agent_pid(self):
        self.db.ingest(reason="manual")
        original_snapshot = local_db.process_snapshot
        original_stamps = local_db.agent_root_stamps
        try:
            local_db.process_snapshot = lambda: {"workbuddy-app": {101}}
            local_db.agent_root_stamps = lambda home: {a: 0 for a in AGENT_IDS}
            watcher = AgentLaunchWatcher(self.db, self.home, min_interval=60, tick=5)
            self.assertEqual(watcher.check(), None)  # no new pid
            local_db.process_snapshot = lambda: {"workbuddy-app": {101, 202}}
            self.assertEqual(watcher.check(), None)  # debounced, deferred
            self.assertIn("workbuddy", watcher._deferred)
            self.db.last_ingest_at = time.time() - 120
            stats = watcher.check()
            self.assertEqual(stats["reason"], "agent-launch")
            self.assertEqual(stats["detected"], ["workbuddy"])
            self.assertEqual(watcher._deferred, set())
        finally:
            local_db.process_snapshot = original_snapshot
            local_db.agent_root_stamps = original_stamps

    def test_launch_watcher_bootstraps_empty_database(self):
        original_snapshot = local_db.process_snapshot
        original_stamps = local_db.agent_root_stamps
        try:
            local_db.process_snapshot = lambda: {}
            local_db.agent_root_stamps = lambda home: {a: 0 for a in AGENT_IDS}
            watcher = AgentLaunchWatcher(self.db, self.home, min_interval=60, tick=5)
            stats = watcher.check()
            self.assertEqual(stats["reason"], "bootstrap")
            self.assertEqual(self.db.status()["totalRecords"], 1)
        finally:
            local_db.process_snapshot = original_snapshot
            local_db.agent_root_stamps = original_stamps

    def test_agent_exit_does_final_ingest_and_drops_deferred(self):
        self.db.ingest(reason="manual")
        original_snapshot = local_db.process_snapshot
        original_stamps = local_db.agent_root_stamps
        try:
            local_db.process_snapshot = lambda: {"workbuddy-app": {101}}
            local_db.agent_root_stamps = lambda home: {a: 0 for a in AGENT_IDS}
            watcher = AgentLaunchWatcher(self.db, self.home, min_interval=60, tick=5)
            watcher._deferred.add("workbuddy")
            self.assertFalse(watcher.should_finish())
            local_db.process_snapshot = lambda: {}
            stats = watcher.check()
            self.assertEqual(stats["reason"], "agent-exit")
            self.assertEqual(stats["exited"], ["workbuddy"])
            self.assertNotIn("workbuddy", watcher._deferred)
            self.assertIsNotNone(self.db.last_exit_ingest_at)
            self.assertIn("agent-exit", (self.dbroot / "ingest-log.jsonl").read_text(
                encoding="utf-8"))
            self.assertTrue(watcher.should_finish())
            self.assertIsNotNone(self.db.status()["lastExitIngestAt"])
        finally:
            local_db.process_snapshot = original_snapshot
            local_db.agent_root_stamps = original_stamps

    def test_watcher_thread_stops_when_all_agents_exit_and_rearms(self):
        self.db.ingest(reason="manual")
        original_snapshot = local_db.process_snapshot
        original_stamps = local_db.agent_root_stamps
        try:
            local_db.process_snapshot = lambda: {"workbuddy-app": {101}}
            local_db.agent_root_stamps = lambda home: {a: 0 for a in AGENT_IDS}
            watcher = AgentLaunchWatcher(self.db, self.home, min_interval=60, tick=0.05)
            thread = watcher.start()
            local_db.process_snapshot = lambda: {}
            deadline = time.time() + 4
            while thread.is_alive() and time.time() < deadline:
                time.sleep(0.05)
            self.assertFalse(thread.is_alive())
            self.assertTrue(watcher._finished)
            self.assertEqual(self.db.launch_watch, "stopped-no-agents")
            self.db._on_activity = watcher.ensure_running
            self.db.note_activity()  # any HTTP activity re-arms the watcher
            self.assertEqual(self.db.launch_watch, "running")
            self.assertFalse(watcher.ensure_running())  # already running
            watcher.stop()
        finally:
            local_db.process_snapshot = original_snapshot
            local_db.agent_root_stamps = original_stamps

    def test_rearm_grace_keeps_watching_for_a_late_launch(self):
        self.db.ingest(reason="manual")
        original_snapshot = local_db.process_snapshot
        original_stamps = local_db.agent_root_stamps
        try:
            local_db.process_snapshot = lambda: {}
            local_db.agent_root_stamps = lambda home: {a: 0 for a in AGENT_IDS}
            watcher = AgentLaunchWatcher(self.db, self.home, min_interval=60,
                                         tick=5, rearm_grace=2.0)
            watcher._finished = True  # emulate a natural "no agents" stop
            self.assertTrue(watcher.ensure_running())
            self.assertGreater(watcher._rearmed_at, 0)
            self.assertFalse(watcher.should_finish())       # inside grace
            self.assertTrue(watcher.should_finish(now=time.time() + 3))
            self.assertFalse(watcher.ensure_running())      # already running
            self.assertEqual(self.db.launch_watch, "running")
            watcher.stop()
        finally:
            local_db.process_snapshot = original_snapshot
            local_db.agent_root_stamps = original_stamps

    def test_process_signal_helpers(self):
        snap = {"workbuddy-app": {1, 2}, "trae cn": {3}, "unrelated": {4}}
        pids = local_db.agent_pids(snap)
        self.assertEqual(pids["workbuddy"], {1, 2})
        self.assertEqual(pids["trae"], {3})
        self.assertEqual(pids["codebuddy"], set())

    def test_normalise_event_matches_server_wrapper(self):
        row = {"role": "user", "timestamp": 1,
               "content": [{"type": "text", "text": "hi"}]}
        self.assertEqual(Bridge._normalise_agent_event("workbuddy", row, None),
                         normalise_event("workbuddy", row, "full"))

    def test_cached_hit_respects_max_scan_bytes(self):
        self.db.ingest(reason="manual")
        bridge = Bridge(self.home / "bridge", self.home / ".dsh", "token",
                        session_index=self.index, allowed_agents=["workbuddy"],
                        local_db=self.db)
        status, result = bridge.process(self._bridge_request(bridge))
        self.assertEqual(result["source"], "local-database")
        self.assertEqual(result["totalMatched"], 3)
        req = self._bridge_request(bridge)
        req["id"] = "req-db-cap"
        req["policy"]["idempotencyKey"] = "req-db-cap"
        req["action"]["maxScanBytes"] = 10
        status, capped = bridge.process(req)
        self.assertEqual(capped["source"], "local-database")
        self.assertTrue(capped["databaseHit"])
        self.assertLess(capped["totalMatched"], 3)
        self.assertEqual(capped["truncatedBy"], "scanCap")
        self.assertTrue(capped["hasMore"])

    def test_new_session_is_discovered_by_id_on_read(self):
        self.db.ingest(reason="manual")
        new_id = "22222222-2222-2222-2222-222222222222"
        self._seed(new_id, "新会话")
        bridge = Bridge(self.home / "bridge", self.home / ".dsh", "token",
                        session_index=self.index, allowed_agents=["workbuddy"],
                        local_db=self.db)
        req = self._bridge_request(bridge, sid=new_id)
        req["id"] = "req-new"
        req["policy"]["idempotencyKey"] = "req-new"
        status, result = bridge.process(req)
        self.assertEqual(status, "done")
        self.assertEqual(result["source"], "agent-ndjson")
        self.assertTrue(result["databaseUpdated"])
        self.assertEqual(result["totalMatched"], 3)
        meta = json.loads((self.dbroot / "workbuddy" / "meta.json").read_text(
            encoding="utf-8"))
        self.assertIn(new_id, [r["canonicalSessionId"] for r in meta["records"]])

    def test_update_on_access_fingerprint_describes_cached_events(self):
        self.db.ingest(reason="manual")
        rec = self.index.get("workbuddy", UUID)
        events, scanned, partial, truncated = collect_events(rec)
        self._seed(UUID, "并发改写", n=4)  # source changes before write-back
        ok = self.db.update_on_access("workbuddy", rec, events, scanned=scanned,
                                      partial=partial, truncated=truncated)
        self.assertTrue(ok)
        newer = self.index.get("workbuddy", UUID)
        path = self.db.session_path("workbuddy", UUID)
        self.assertTrue(self.db._cache_stale(newer, path))
        self.assertEqual(self.db.read_cached("workbuddy", UUID)["events"][0]["text"],
                         "第一条-0")

    def test_pending_survives_ingest_when_body_still_skipped(self):
        index2 = SessionIndex(self.home / "bridge2", self.home)
        db2 = LocalDatabase(self.home / "database2", index2, cache_max_events=2)
        db2.ensure_layout()
        db2.ingest(reason="manual")
        rec = index2.get("workbuddy", UUID)
        events, scanned, partial, truncated = collect_events(rec)
        self.assertFalse(db2.update_on_access("workbuddy", rec, events, scanned=scanned))
        self.assertEqual(db2.pending_count(), 1)
        stats = db2.ingest(reason="manual")
        self.assertEqual(stats["bodySkipped"], 1)
        self.assertEqual(db2.pending_count(), 1)
        self.assertEqual(db2.status()["skipMarkers"], 1)

    def test_skip_marker_avoids_rescanning_unchanged_body(self):
        index2 = SessionIndex(self.home / "bridge3", self.home)
        db2 = LocalDatabase(self.home / "database3", index2, cache_max_events=1)
        db2.ensure_layout()
        original = local_db.collect_events
        calls = []

        def counting(record, *args, **kwargs):
            calls.append(record.canonical_id)
            return original(record, *args, **kwargs)

        local_db.collect_events = counting
        try:
            db2.ingest(reason="manual")
            self.assertEqual(len(calls), 1)
            stats = db2.ingest(reason="manual")
            self.assertEqual(len(calls), 1)  # marker hit: no rescan
            self.assertEqual(stats["bodySkipped"], 1)
            self._seed(UUID, "改动后", n=4)  # fingerprint changes
            db2.ingest(reason="manual")
            self.assertEqual(len(calls), 2)
        finally:
            local_db.collect_events = original

    def test_collect_events_malformed_middle_line_is_not_partial_tail(self):
        self.index.refresh(agents=["workbuddy"])
        rec = self.index.get("workbuddy", UUID)
        path = Path(rec.primary_location)
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join([lines[0], "{broken", lines[1], lines[2]]) + "\n",
                        encoding="utf-8")
        events, scanned, partial, truncated = collect_events(rec)
        self.assertEqual(len(events), 3)
        self.assertFalse(partial)
        path.write_text("\n".join(lines) + "\n{broken", encoding="utf-8")
        events, scanned, partial, truncated = collect_events(rec)
        self.assertEqual(len(events), 3)
        self.assertTrue(partial)

    def test_multipart_read_is_chronological(self):
        """Subagent parts must not break offset/tail chronology.

        Parts are concatenated in path order and subagent logs are usually much
        older than the main log's tail, so the merged stream has to be sorted by
        event time for ``offset``/``order=tail`` to match the timeline.
        """
        path = self._seed(UUID, "main", n=3)
        sub_dir = path.parent / UUID / "subagents"
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "agent-old.jsonl").write_text("\n".join(json.dumps({
            "type": "message", "role": "assistant",
            "timestamp": 1600000000000 + i,
            "content": [{"type": "text", "text": f"old-{i}"}],
        }, ensure_ascii=False) for i in range(2)) + "\n", encoding="utf-8")
        self.index.refresh(agents=["workbuddy"])
        rec = self.index.get("workbuddy", UUID)
        self.assertGreater(len(rec.parts), 1)
        events, _, _, _ = collect_tail_events(rec)
        stamps = [event["at"] for event in events]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(events[-1]["text"], "main-2")
        merged = local_db._merge_parts_by_time([
            {"at": 1700000000000, "text": "main"},
            {"at": 1600000000000, "text": "old"},
        ])
        self.assertEqual([event["text"] for event in merged], ["old", "main"])

    def test_concurrent_rearm_starts_only_one_thread(self):
        self.db.ingest(reason="manual")
        original_snapshot = local_db.process_snapshot
        original_stamps = local_db.agent_root_stamps
        try:
            local_db.process_snapshot = lambda: {}
            local_db.agent_root_stamps = lambda home: {a: 0 for a in AGENT_IDS}
            watcher = AgentLaunchWatcher(self.db, self.home, min_interval=60,
                                         tick=5, rearm_grace=5.0)
            watcher._finished = True
            results = []
            barrier = threading.Barrier(8)

            def call():
                barrier.wait()
                results.append(watcher.ensure_running())

            threads = [threading.Thread(target=call) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)
            self.assertEqual(results.count(True), 1)
            self.assertEqual(self.db.launch_watch, "running")
            watcher.stop()
        finally:
            local_db.process_snapshot = original_snapshot
            local_db.agent_root_stamps = original_stamps

    # ---- Bridge wiring -----------------------------------------------------

    def _bridge_request(self, bridge, sid=UUID):
        return {
            "version": 1, "id": "req-db", "ts": "now",
            "from": {"agent": "workbuddy"}, "auth": {"token": "token"},
            "agent": "workbuddy",
            "target": {"kind": "session", "sessionId": sid},
            "action": {"type": "read", "scope": "messages"},
            "policy": {"idempotencyKey": "req-db"},
        }

    def test_bridge_read_database_hit_then_access_update(self):
        self.db.ingest(reason="manual")
        bridge = Bridge(self.home / "bridge", self.home / ".dsh", "token",
                        session_index=self.index, allowed_agents=["workbuddy"],
                        local_db=self.db)
        status, result = bridge.process(self._bridge_request(bridge))
        self.assertEqual(status, "done")
        self.assertEqual(result["source"], "local-database")
        self.assertTrue(result["databaseHit"])
        self.assertFalse(result["databaseUpdated"])
        self.assertEqual(result["events"][0]["text"], "第一条-0")

        self.db.session_path("workbuddy", UUID).unlink()
        status, result = bridge.process(self._bridge_request(bridge))
        self.assertEqual(status, "done")
        self.assertEqual(result["source"], "agent-ndjson")
        self.assertFalse(result["databaseHit"])
        self.assertTrue(result["databaseUpdated"])
        self.assertIsNotNone(self.db.read_cached("workbuddy", UUID))
        status, result = bridge.process(self._bridge_request(bridge))
        self.assertTrue(result["databaseHit"])


class BoundedExitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.dbroot = self.home / "database"
        self.index = SessionIndex(self.home / "bridge", self.home)
        self.db = LocalDatabase(self.dbroot, self.index)
        self.db.ensure_layout()
        self._seed(UUID, "收尾")

    def tearDown(self):
        self.tmp.cleanup()

    def _seed(self, sid, text="hi", n=3):
        path = self.home / f".workbuddy/projects/proj/{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps({
            "type": "message", "sessionId": sid, "cwd": "E:\\p",
            "timestamp": 1700000000000 + i, "role": "user",
            "content": [{"type": "text", "text": f"{text}-{i}"}],
        }, ensure_ascii=False) for i in range(n)) + "\n", encoding="utf-8")
        return path

    def test_expired_deadline_still_refreshes_metadata_and_leaves_pending(self):
        stats = self.db.ingest(reason="bridge-exit", deadline=time.time() - 1)
        self.assertEqual(stats["bodyCached"], 0)
        self.assertEqual(stats["phase"], "metadata-only")
        self.assertEqual(self.db.pending_count(), 1)
        meta = json.loads((self.dbroot / "workbuddy" / "meta.json").read_text(
            encoding="utf-8"))
        self.assertEqual(meta["count"], 1)
        manifest = json.loads((self.dbroot / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["lastExitIngestAt"])
        self.assertIn("bridge-exit", (self.dbroot / "ingest-log.jsonl").read_text(
            encoding="utf-8"))

    def test_deadline_midway_caches_some_and_keeps_rest_pending(self):
        for i in (2, 3, 4):
            self._seed(f"{i}{i}{i}{i}{i}{i}{i}{i}-2222-2222-2222-222222222222", f"会话{i}")
        original_collect = local_db.collect_events

        class FakeTime:
            def __init__(self):
                self.t = 1000.0

            def time(self):
                return self.t

            def sleep(self, seconds):
                self.t += seconds

        fake = FakeTime()

        def slow_collect(record, *args, **kwargs):
            fake.t += 1.0
            return original_collect(record, *args, **kwargs)

        with mock.patch.object(local_db, "time", fake), \
                mock.patch.object(local_db, "collect_events", side_effect=slow_collect):
            stats = self.db.ingest(reason="bridge-exit", deadline=1002.5)
        self.assertEqual(stats["phase"], "partial")
        self.assertEqual(stats["bodyCached"], 3)
        self.assertEqual(self.db.pending_count(), 1)
        self.assertTrue(self.db.needs_ingest())
        # The metadata phase always wrote a complete manifest.
        manifest = json.loads((self.dbroot / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["totalRecords"], 4)

    def test_busy_writer_is_waited_for_briefly_then_skipped(self):
        self.db._writer_busy = True
        started = time.time()
        stats = self.db.ingest(reason="bridge-exit", busy_wait=0.15,
                               deadline=time.time() + 2)
        elapsed = time.time() - started
        self.assertEqual(stats["skipped"], "ingest_in_progress")
        self.assertLess(elapsed, 0.8)
        self.assertGreaterEqual(elapsed, 0.1)
        self.db._writer_busy = False

    def test_last_exit_ingest_at_is_persisted_and_reloaded(self):
        self.db.ingest(reason="bridge-exit", deadline=time.time() + 5)
        fresh_index = SessionIndex(self.home / "bridge2", self.home)
        fresh_db = LocalDatabase(self.dbroot, fresh_index)
        self.assertTrue(fresh_db.load_into_index())
        self.assertIsNotNone(fresh_db.status()["lastExitIngestAt"])
        self.assertEqual(fresh_db.last_exit_ingest_at, self.db.last_exit_ingest_at)

    def test_bounded_exit_runs_ingest_once_and_closes_server(self):
        from function_bridge.server import _bounded_exit

        class FakeServer:
            closed = False

            def server_close(self):
                self.closed = True

        server = FakeServer()
        _bounded_exit(self.db, None, server, 5)
        self.assertTrue(server.closed)
        lines = [json.loads(line) for line in (self.dbroot / "ingest-log.jsonl").read_text(
            encoding="utf-8").strip().splitlines()]
        exits = [row for row in lines if row.get("reason") == "bridge-exit"]
        self.assertEqual(len(exits), 1)
        self.assertIn("phase", exits[0])
        manifest = json.loads((self.dbroot / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["lastExitIngestAt"])

    def test_bounded_exit_logs_failure_and_still_closes(self):
        from function_bridge.server import _bounded_exit

        class FakeServer:
            closed = False

            def server_close(self):
                self.closed = True

        def interrupted(**kwargs):
            raise KeyboardInterrupt()

        self.db.ingest = interrupted
        server = FakeServer()
        _bounded_exit(self.db, None, server, 5)
        self.assertTrue(server.closed)
        log = (self.dbroot / "ingest-log.jsonl").read_text(encoding="utf-8")
        self.assertIn("bridge_exit_ingest_failed", log)

    def test_bounded_exit_timeout_zero_disables_ingest(self):
        from function_bridge.server import _bounded_exit

        class FakeServer:
            closed = False

            def server_close(self):
                self.closed = True

        server = FakeServer()
        _bounded_exit(self.db, None, server, 0)
        self.assertTrue(server.closed)
        self.assertFalse((self.dbroot / "ingest-log.jsonl").exists())

    def test_bounded_exit_without_database_just_closes(self):
        from function_bridge.server import _bounded_exit

        class FakeServer:
            closed = False

            def server_close(self):
                self.closed = True

        server = FakeServer()
        _bounded_exit(None, None, server, 5)
        self.assertTrue(server.closed)


class DatabaseEndpointTests(unittest.TestCase):
    def setUp(self):
        from function_bridge.server import Handler
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.dbroot = self.home / "database"
        (self.home / ".workbuddy/projects/proj").mkdir(parents=True)
        (self.home / f".workbuddy/projects/proj/{UUID}.jsonl").write_text(
            json.dumps({"type": "message", "sessionId": UUID, "cwd": "E:\\p",
                        "timestamp": 1, "content": [{"type": "text", "text": "hi"}]}) + "\n",
            encoding="utf-8")
        self.index = SessionIndex(self.home / "bridge", self.home)
        self.db = LocalDatabase(self.dbroot, self.index)
        self.db.ensure_layout()
        self.db.ingest(reason="manual")
        self.bridge = Bridge(self.home / "bridge", self.home / ".dsh", "token",
                             session_index=self.index, allowed_agents=["workbuddy"],
                             read_only_token="readonly", local_db=self.db)
        self.previous_bridge = getattr(Handler, "bridge", None)
        Handler.bridge = self.bridge
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        from function_bridge.server import Handler
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        Handler.bridge = self.previous_bridge
        self.tmp.cleanup()

    def _call(self, path, method="GET", body=None, token="token"):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     data=data, method=method)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def test_status_endpoint_shows_classification(self):
        code, payload = self._call("/v2/database/status")
        self.assertEqual(code, 200)
        self.assertEqual(payload["agents"]["workbuddy"], 1)
        self.assertEqual(payload["totalRecords"], 1)
        self.assertEqual(payload["trigger"]["mode"], "on-agent-launch")

    def test_manual_ingest_requires_full_token(self):
        code, payload = self._call("/v2/database/ingest", "POST", {}, token="readonly")
        self.assertEqual(code, 403)
        self.assertEqual(payload["error"], "readonly_token")
        code, payload = self._call("/v2/database/ingest", "POST", {})
        self.assertEqual(code, 200)
        self.assertEqual(payload["reason"], "manual")

    def test_health_still_needs_no_token(self):
        self.db.last_activity = 0
        code, payload = self._call("/health", token=None)
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(set(payload["database"]), {"enabled", "stale"})
        self.assertEqual(self.db.last_activity, 0)  # /health must not re-arm
        code, _ = self._call("/v2/database/status")
        self.assertEqual(code, 200)
        self.assertGreater(self.db.last_activity, 0)

    def test_search_audit_does_not_store_raw_query(self):
        code, payload = self._call("/v2/search", "POST",
                                   {"query": "secret-hunter2 冰美式咖啡", "limit": 5})
        self.assertEqual(code, 200)
        self.assertIn("searchBackend", payload)
        lines = (self.home / "bridge" / "audit.jsonl").read_text(
            encoding="utf-8").strip().splitlines()
        last = json.loads(lines[-1])
        self.assertEqual(last["event"], "search")
        self.assertNotIn("secret-hunter2", json.dumps(last, ensure_ascii=False))
        self.assertIn("queryHmac", last)
        self.assertEqual(last["queryLength"], len("secret-hunter2 冰美式咖啡"))


if __name__ == "__main__":
    unittest.main()
