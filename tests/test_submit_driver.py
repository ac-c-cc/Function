"""Unit tests for the submit driver and its bridge wiring.

These are additive: the v1 suites (test_server / test_resolve / test_resolve_v2)
are untouched. No live dsh-tui endpoint is required -- a transport callable
stands in for the named pipe, and every path lives in a temp directory.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.server import Bridge  # noqa: E402
from function_bridge.submit_driver import SubmitDriver  # noqa: E402

SESSION = "session-22222222-2222-2222-2222-222222222222"
BARE = "22222222-2222-2222-2222-222222222222"


class SubmitDriverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dsh = root / "dsh"
        self.inject = root / "inject"
        self.inject.mkdir(parents=True)
        self.root = root
        self.sent: list[tuple[str, list[str]]] = []
        self.audit_events: list[tuple[str, dict]] = []
        self.driver = SubmitDriver(
            self.dsh,
            root / "queue",
            lambda event, **fields: self.audit_events.append((event, fields)),
            inject_dir=self.inject,
            transport=self.transport,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def transport(self, socket_path: str, lines: list[str]) -> None:
        self.sent.append((socket_path, lines))

    def bind(self, session_id: str = SESSION) -> None:
        (self.inject / "servers.json").write_text(json.dumps([{
            "pid": 4242,
            "sessionId": session_id,
            "cwd": "E:/work",
            "socketPath": "\\\\.\\pipe\\dsh-tui-inject-" + session_id,
            "startedAt": 1,
        }]), encoding="utf-8")

    def projection(self, *, busy: bool = False, active: list | None = None,
                   session_id: str = SESSION) -> None:
        folder = self.dsh / "storages" / "session_projcache" / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        rows = {
            "turnBoundary": {"val": {"openTurnStartSeq": 7 if busy else None}},
            "userQuestions": {"val": {"questions": {"active": active or []}}},
            "titleInput": {"val": {"lastSeq": 3}},
        }
        (folder / f"{session_id}.json").write_text(
            json.dumps({"record": {"rows": rows}}), encoding="utf-8"
        )

    def submit(self, **overrides):
        options = {
            "request_id": "req-1",
            "session_id": SESSION,
            "text": "继续排查",
            "ts": None,
            "ttl_ms": 30_000,
        }
        options.update(overrides)
        return self.driver.submit(**options)

    def test_delivers_append_then_submit(self) -> None:
        self.bind()
        result = self.submit()
        self.assertEqual(result["submitState"], "submitted")
        self.assertEqual(result["delivery"], "inject_channel")
        self.assertEqual(len(self.sent), 1)
        path, lines = self.sent[0]
        self.assertTrue(path.endswith(SESSION))
        self.assertEqual([json.loads(line)["type"] for line in lines],
                         ["prompt.append", "command.execute"])
        self.assertEqual(json.loads(lines[0])["text"], "继续排查")
        self.assertEqual(json.loads(lines[1])["command"], "prompt.submit")

    def test_no_endpoint_queues_with_legacy_code(self) -> None:
        result = self.submit()
        self.assertEqual(result["submitState"], "queued")
        self.assertTrue(result["queued"])
        self.assertEqual(result["error"], "not_implemented")
        self.assertEqual(self.sent, [])
        queue_files = list((self.root / "queue" / "submit").glob("*.jsonl"))
        self.assertEqual(len(queue_files), 1)
        row = json.loads(queue_files[0].read_text(encoding="utf-8").strip())
        self.assertEqual(row["text"], "继续排查")

    def test_needs_input_withholds(self) -> None:
        self.bind()
        self.projection(active=[{"id": "q1"}])
        result = self.submit()
        self.assertEqual(result["submitState"], "needs_input")
        self.assertEqual(result["error"], "session_needs_input")
        self.assertEqual(self.sent, [])

    def test_expired_ttl_sends_nothing(self) -> None:
        self.bind()
        result = self.submit(ts="2020-01-01T00:00:00Z", ttl_ms=1000)
        self.assertEqual(result["submitState"], "expired")
        self.assertEqual(self.sent, [])

    def test_busy_marks_inbox_queued(self) -> None:
        self.bind()
        self.projection(busy=True)
        result = self.submit()
        self.assertEqual(result["submitState"], "submitted")
        self.assertTrue(result["inboxQueued"])

    def test_require_confirm_blocks(self) -> None:
        self.bind()
        result = self.submit(require_confirm=True, human_approved=False)
        self.assertEqual(result["submitState"], "needs_input")
        self.assertEqual(result["error"], "needs_human_confirm")
        self.assertEqual(self.sent, [])

    def test_drain_delivers_after_bind(self) -> None:
        first = self.submit()
        self.assertEqual(first["submitState"], "queued")
        self.bind()
        delivered = self.driver.drain()
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][0], "req-1")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(list((self.root / "queue" / "submit").glob("*.jsonl")), [])

    def test_session_prefix_variant_matches(self) -> None:
        self.bind(BARE)
        result = self.submit()
        self.assertEqual(result["submitState"], "submitted")


class BridgeSubmitWiringTests(unittest.TestCase):
    """The server routes prompt.submit through the driver, not a stub."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dsh = root / "dsh"
        session_dir = self.dsh / "sessions" / "work--w" / SESSION
        session_dir.mkdir(parents=True)
        (session_dir / "session.v4.jsonl.zstd").write_bytes(b"log")
        self.inject = root / "inject"
        self.inject.mkdir()
        env = {"DSH_TUI_INJECT_DIR": str(self.inject)}
        self.patch = mock.patch.dict(os.environ, env)
        self.patch.start()
        self.bridge = Bridge(root / "bridge", self.dsh, "token")
        self.sent: list[str] = []
        self.bridge.submit_driver.transport = lambda path, lines: self.sent.append(path)

    def tearDown(self) -> None:
        self.patch.stop()
        self.tmp.cleanup()

    def request(self, **action_overrides):
        action = {"type": "prompt", "text": "验收 submit", "mode": "submit"}
        action.update(action_overrides)
        return {
            "version": 1,
            "id": "req-wire-1",
            # Fresh timestamp: the driver enforces policy.ttlMs against `ts`,
            # so a hard-coded date turns these tests into a time bomb.
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "from": {"agent": "workbuddy"},
            "auth": {"token": "token"},
            "target": {"kind": "session", "sessionId": SESSION},
            "action": action,
            "policy": {"dryRun": False, "requireConfirm": False,
                       "ttlMs": 30000, "idempotencyKey": "req-wire-1"},
            "reply": {"mode": "sync"},
        }

    def test_submit_returns_done_when_bound(self) -> None:
        (self.inject / "servers.json").write_text(json.dumps([{
            "pid": 1, "sessionId": SESSION, "cwd": "E:/w",
            "socketPath": "\\\\.\\pipe\\dsh-tui-inject-" + SESSION, "startedAt": 1,
        }]), encoding="utf-8")
        status, result = self.bridge.process(self.request())
        self.assertEqual(status, "done")
        self.assertEqual(result["delivery"], "inject_channel")
        self.assertEqual(len(self.sent), 1)

    def test_submit_without_endpoint_keeps_v1_contract(self) -> None:
        status, result = self.bridge.process(self.request())
        self.assertEqual(status, "failed")
        self.assertEqual(result["error"], "not_implemented")
        self.assertTrue(result["queued"])
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()