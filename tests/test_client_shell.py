"""Tests for the shell helpers in ``function_bridge.client`` (P0-1/P0-2)."""
from __future__ import annotations

import os
import socket
import tempfile
import unittest
from pathlib import Path

from function_bridge import client


class LockFileTests(unittest.TestCase):
    def test_lock_roundtrip_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(client.read_lock(root))
            client.write_lock(root, 4321, 8765)
            lock = client.read_lock(root)
            self.assertIsNotNone(lock)
            self.assertEqual(lock["pid"], 4321)
            self.assertEqual(lock["port"], 8765)
            self.assertIn("startedAt", lock)
            client.clear_lock(root)
            self.assertIsNone(client.read_lock(root))

    def test_lock_ignores_corrupt_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client.lock_path(root).write_text("{not-json", encoding="utf-8")
            self.assertIsNone(client.read_lock(root))
            client.lock_path(root).write_text('{"pid": "nope"}', encoding="utf-8")
            self.assertIsNone(client.read_lock(root))


class PidAliveTests(unittest.TestCase):
    def test_self_is_alive(self) -> None:
        self.assertTrue(client.pid_alive(os.getpid()))

    def test_bogus_pid_is_not_alive(self) -> None:
        self.assertFalse(client.pid_alive(0))
        self.assertFalse(client.pid_alive(-1))
        self.assertFalse(client.pid_alive(2_000_000_000))


class PortProbeTests(unittest.TestCase):
    def test_port_open_follows_listener(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            self.assertTrue(client.port_open("127.0.0.1", port))
            server.close()
            self.assertFalse(client.port_open("127.0.0.1", port))


class SplitBaseTests(unittest.TestCase):
    def test_defaults(self) -> None:
        self.assertEqual(client.split_base("http://127.0.0.1:8765"), ("127.0.0.1", 8765))
        self.assertEqual(client.split_base("http://localhost"), ("localhost", 8765))


if __name__ == "__main__":
    unittest.main()
