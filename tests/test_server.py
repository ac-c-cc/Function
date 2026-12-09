import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from function_bridge.server import Bridge  # noqa: E402


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dsh_home = root / "dsh"
        session = self.dsh_home / "sessions" / "work--path" / "session-11111111-1111-1111-1111-111111111111"
        session.mkdir(parents=True)
        (session / "session.v4.jsonl.zstd").write_bytes(b"test")
        self.bridge = Bridge(root / "bridge", self.dsh_home, "token")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sessions_and_resolve(self) -> None:
        sessions = self.bridge.sessions()
        self.assertEqual(len(sessions), 1)
        result = self.bridge.resolve("11111111")
        self.assertEqual(result["count"], 1)
        self.assertFalse(result["ambiguous"])

    def test_validate_bad_action(self) -> None:
        request = {
            "version": 1,
            "id": "req-1",
            "ts": "now",
            "from": {"agent": "workbuddy"},
            "auth": {"token": "token"},
            "target": {"kind": "session", "sessionId": "session-11111111-1111-1111-1111-111111111111"},
            "action": {"type": "nope"},
            "policy": {"idempotencyKey": "req-1"},
        }
        self.assertIn("unknown action type", self.bridge.validate(request))

    def test_delete_real_is_denied(self) -> None:
        request = {
            "version": 1,
            "id": "req-2",
            "ts": "now",
            "from": {"agent": "workbuddy"},
            "auth": {"token": "token"},
            "target": {"kind": "session", "sessionId": "session-11111111-1111-1111-1111-111111111111"},
            "action": {"type": "delete_session", "sessionId": "session-11111111-1111-1111-1111-111111111111", "intent": "trash", "dryRun": False},
            "policy": {"idempotencyKey": "req-2"},
        }
        status, result = self.bridge.process(request)
        self.assertEqual(status, "failed")
        self.assertEqual(result["error"], "needs_human_confirm")


if __name__ == "__main__":
    unittest.main()
