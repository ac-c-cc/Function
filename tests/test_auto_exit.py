"""Tests for the P1 process-level auto-exit decision and exit bookkeeping."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from function_bridge.local_db import LocalDatabase
from function_bridge.server import _auto_exit_decision


def decide(**overrides):
    base = dict(
        now=1000.0, started=0.0, no_agents_since=None, last_activity=1000.0,
        inflight=0, writer_busy=False, exit_when_no_agents=True,
        no_agent_grace=20.0, idle_exit_after=0.0, min_uptime=60.0,
    )
    base.update(overrides)
    return _auto_exit_decision(
        base["now"], base["started"], base["no_agents_since"], base["last_activity"],
        base["inflight"], base["writer_busy"],
        exit_when_no_agents=base["exit_when_no_agents"],
        no_agent_grace=base["no_agent_grace"],
        idle_exit_after=base["idle_exit_after"],
        min_uptime=base["min_uptime"],
    )


class AutoExitDecisionTests(unittest.TestCase):
    def test_respects_min_uptime(self) -> None:
        self.assertIsNone(decide(now=30.0, no_agents_since=0.0))

    def test_waits_for_full_no_agent_window(self) -> None:
        self.assertIsNone(decide(now=1000.0, no_agents_since=1000.0 - 30.0, last_activity=900.0))
        self.assertEqual(decide(now=1000.0, no_agents_since=1000.0 - 36.0, last_activity=900.0),
                         "no-agent-exit")

    def test_requires_quiet_period(self) -> None:
        self.assertIsNone(decide(now=1000.0, no_agents_since=900.0, last_activity=990.0))
        self.assertEqual(decide(now=1000.0, no_agents_since=900.0, last_activity=960.0),
                         "no-agent-exit")

    def test_blocked_by_inflight_and_writer(self) -> None:
        self.assertIsNone(decide(now=1000.0, no_agents_since=900.0, inflight=1))
        self.assertIsNone(decide(now=1000.0, no_agents_since=900.0, writer_busy=True))

    def test_agents_present_never_exits(self) -> None:
        self.assertIsNone(decide(now=10000.0, no_agents_since=None))

    def test_idle_exit_is_independent_of_agents(self) -> None:
        self.assertEqual(decide(now=1000.0, started=0.0, last_activity=900.0,
                                idle_exit_after=60.0), "idle-exit")
        self.assertIsNone(decide(now=1000.0, started=0.0, last_activity=990.0,
                                 idle_exit_after=60.0))

    def test_disabled_by_default(self) -> None:
        self.assertIsNone(decide(now=10000.0, no_agents_since=0.0,
                                 exit_when_no_agents=False, idle_exit_after=0.0))


class ProcessExitBookkeepingTests(unittest.TestCase):
    def _db(self, tmp: str) -> LocalDatabase:
        db = LocalDatabase(Path(tmp), object())
        db.ensure_layout()
        return db

    def test_skipped_exit_keeps_legacy_field_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = self._db(tmp)
            db.note_process_exit("no-agent-exit", skipped=True)
            self.assertTrue(db.last_exit_ingest_skipped)
            self.assertIsNone(db.last_process_exit_ingest_at)
            manifest = json.loads(db.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["lastExitReason"], "no-agent-exit")
            self.assertTrue(manifest["lastExitIngestSkipped"])
            self.assertNotIn("lastProcessExitIngestAt", manifest)

    def test_completed_exit_records_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = self._db(tmp)
            db.note_process_exit("idle-exit", skipped=False)
            self.assertFalse(db.last_exit_ingest_skipped)
            self.assertIsNotNone(db.last_process_exit_ingest_at)
            manifest = json.loads(db.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["lastExitReason"], "idle-exit")
            self.assertIn("lastProcessExitIngestAt", manifest)


if __name__ == "__main__":
    unittest.main()
