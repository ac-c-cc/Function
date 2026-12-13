#!/usr/bin/env python3
"""Black-box end-to-end communication test for function-bridge, WITHOUT Orca.

Starts a REAL bridge server as a subprocess and drives it only over
127.0.0.1 HTTP (function_bridge.client CLI + raw urllib). No `orca` command
is invoked anywhere in this file.

Acceptance checklist comes from the DeepSeek Harness reply on 2026-12-09
(section "3）不依赖 Orca 的端到端验收（单脚本黑盒）"), recorded in
docs/session-archive-2026-12-09.md.

Only dedicated throwaway test sessions are ever touched.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

REPO = Path(__file__).resolve().parents[1]
TOKEN = "tok-e2e-communication"
ORCA_COMMANDS = 0  # explicit guarantee: this test never calls Orca


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def http(method: str, base: str, path: str, body=None, token: str = TOKEN, timeout: int = 10):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def cli(base: str, env: dict, *args: str):
    completed = subprocess.run(
        [sys.executable, "-m", "function_bridge.client", "--base", base, "--token", TOKEN, *args],
        cwd=str(REPO), env=env, capture_output=True, text=True, timeout=30,
    )
    out = completed.stdout.strip()
    try:
        return json.loads(out)
    except Exception:
        return {"_raw": out[:300], "_stderr": completed.stderr.strip()[:300], "_rc": completed.returncode}


def envelope(target: dict, action: dict, request_id: str | None = None) -> dict:
    rid = request_id or f"req-{uuid4().hex}"
    return {
        "version": 1,
        "id": rid,
        # Fresh timestamp: submit enforces policy.ttlMs against `ts`.
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "from": {"agent": "e2e"},
        "auth": {"token": TOKEN},
        "target": target,
        "action": action,
        "policy": {"dryRun": False, "requireConfirm": False, "ttlMs": 30000, "idempotencyKey": rid},
        "reply": {"mode": "sync"},
    }


def line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0


def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    dsh = root / "dsh"
    bridge_root = root / "bridge"
    audit = bridge_root / "audit.jsonl"

    specs = [
        ("work--e2e--alpha", "1", "E2E 专用会话 A：状态同步"),
        ("work--e2e--beta", "3", "Function bridge 端到端沟通测试"),
    ]
    session_ids = []
    for slug, marker, title in specs:
        sid = f"session-{marker * 8}-{marker * 4}-1111-1111-111111111111"
        path = dsh / "sessions" / slug / sid
        path.mkdir(parents=True)
        (path / "session.v4.jsonl.zstd").write_bytes(b"e2e-log")
        (path / "meta.json").write_text(json.dumps({"title": title}, ensure_ascii=False), encoding="utf-8")
        session_ids.append(sid)
    sid_a, sid_b = session_ids

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["FUNCTION_BRIDGE_TOKEN"] = TOKEN
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    log_handle = open(root / "server.log", "a", encoding="utf-8")

    def start_server():
        proc = subprocess.Popen(
            [sys.executable, "-m", "function_bridge.server", "--port", str(port),
             "--root", str(bridge_root), "--dsh-home", str(dsh)],
            cwd=str(REPO), env=env, stdout=log_handle, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("server exited early: " + (root / "server.log").read_text(encoding="utf-8")[-600:])
            try:
                code, _ = http("GET", base, "/health", timeout=2)
                if code == 200:
                    return proc
            except Exception:
                pass
            time.sleep(0.15)
        raise RuntimeError("server health timeout")

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    proc = start_server()
    try:
        # 1. health + loopback latency
        t0 = time.time()
        code, health = http("GET", base, "/health")
        latency_ms = (time.time() - t0) * 1000
        check("GET /health -> 200", code == 200 and health.get("ok") is True, f"code={code}")
        check("loopback p95 target < 2s", latency_ms < 2000, f"{latency_ms:.0f} ms")

        # 2. dedicated test sessions only
        code, sessions = http("GET", base, "/sessions")
        rows = sessions.get("sessions", [])
        check("GET /sessions -> only 2 test sessions", code == 200 and len(rows) == 2,
              f"count={len(rows)}")

        # 3. resolve unique hit + score + audit
        audit_before = line_count(audit)
        resolved = cli(base, env, "resolve", "端到端沟通测试", "--limit", "5")
        hits = resolved.get("candidates", [])
        check("POST /resolve unique hit, score>=0.55",
              resolved.get("count") == 1 and bool(hits) and hits[0]["score"] >= 0.55,
              f"count={resolved.get('count')} score={hits[0]['score'] if hits else None}")
        check("resolve writes audit +1", line_count(audit) == audit_before + 1,
              f"{audit_before} -> {line_count(audit)}")
        exact = cli(base, env, "resolve", "11111111")
        check("sessionId exact is the auto-routable key",
              exact.get("reason") == "session_id_exact" and exact.get("count") == 1,
              f"reason={exact.get('reason')}")

        # 4. message round-trip WITHOUT Orca (draft -> queue journal -> read back)
        message = "E2E 沟通测试消息：不依赖 Orca 的一次往返"
        prompt = cli(base, env, "prompt", sid_a, message, "--mode", "draft")
        result = prompt.get("result", {})
        check("prompt draft -> 202/done, journal_only",
              prompt.get("status") == "done" and result.get("delivery") == "journal_only",
              f"status={prompt.get('status')} delivery={result.get('delivery')}")
        queue_path = bridge_root / "queue" / f"{sid_a}.jsonl"
        queued = [json.loads(line) for line in queue_path.read_text(encoding="utf-8").splitlines()] if queue_path.exists() else []
        check("message round-trip readable from queue journal",
              any(row.get("text") == message for row in queued),
              f"queued={len(queued)} message_match={any(row.get('text') == message for row in queued)}")

        # 5. terminal ack
        code, ack = http("GET", base, f"/ack?id={prompt['id']}")
        check("GET /ack -> terminal state", code == 200 and ack.get("status") == "done",
              f"code={code} status={ack.get('status')}")

        # 6. CLI --wait path reaches the same terminal ack
        waited = cli(base, env, "status", sid_a, "--wait")
        check("client --wait reaches terminal ack", waited.get("status") == "done",
              f"status={waited.get('status')}")

        # 7. submit is refused in v1 (verifies the guard, not a real delivery)
        submit = envelope({"kind": "session", "sessionId": sid_a},
                          {"type": "prompt", "text": "should not be delivered", "mode": "submit"})
        code, submitted = http("POST", base, "/request", submit)
        check("prompt submit refused in v1",
              submitted.get("status") == "failed" and submitted.get("result", {}).get("error") == "not_implemented",
              f"error={submitted.get('result', {}).get('error')}")

        # 8. delete dryRun -> plan, disk unchanged
        before = sorted(str(p.relative_to(dsh)) for p in dsh.rglob("*") if p.is_file())
        dry = envelope({"kind": "session", "sessionId": sid_b},
                       {"type": "delete_session", "sessionId": sid_b, "intent": "trash", "dryRun": True})
        code, dry_ack = http("POST", base, "/request", dry)
        dry_result = dry_ack.get("result", {})
        after = sorted(str(p.relative_to(dsh)) for p in dsh.rglob("*") if p.is_file())
        check("delete dryRun -> plan, disk unchanged",
              dry_ack.get("status") == "done" and dry_result.get("dryRun") is True
              and dry_result.get("mutated") is False and before == after,
              f"mutated={dry_result.get('mutated')} files_stable={before == after}")

        # 9. real delete refused
        real = envelope({"kind": "session", "sessionId": sid_b},
                        {"type": "delete_session", "sessionId": sid_b, "intent": "trash", "dryRun": False})
        code, real_ack = http("POST", base, "/request", real)
        real_error = real_ack.get("result", {}).get("error")
        check("real delete refused",
              real_ack.get("status") == "failed" and real_error == "needs_human_confirm",
              f"error={real_error}")

        # 10. wrong token -> 401
        code, _ = http("GET", base, "/sessions", token="wrong-token")
        check("wrong token -> 401", code == 401, f"code={code}")

        # 11. unknown action -> 400
        bad = envelope({"kind": "session", "sessionId": sid_a}, {"type": "unknown_action"})
        code, _ = http("POST", base, "/request", bad)
        check("unknown action -> 400", code == 400, f"code={code}")

        # 12. idempotent replay -> same ack, no duplicate processing
        replay_body = envelope({"kind": "session", "sessionId": sid_a},
                               {"type": "status", "sessionId": sid_a}, "req-e2e-idempotency")
        _, first = http("POST", base, "/request", replay_body)
        audit_before = line_count(audit)
        _, second = http("POST", base, "/request", replay_body)
        audit_after = line_count(audit)
        check("idempotent replay -> same ackId", first.get("ackId") == second.get("ackId"),
              f"ackId={first.get('ackId')}")
        check("idempotent replay -> no duplicate processing", audit_after == audit_before,
              f"audit {audit_before} -> {audit_after}")

        # 13. journal survives a server restart
        proc.terminate()
        proc.wait(timeout=10)
        proc = start_server()
        _, third = http("POST", base, "/request", replay_body)
        check("journal replay after restart", third.get("ackId") == first.get("ackId"),
              f"ackId={third.get('ackId')}")

        # 14. every request is auditable
        events = [json.loads(line).get("event") for line in audit.read_text(encoding="utf-8").splitlines()]
        check("audit covers accepted/terminal/resolve",
              {"accepted", "terminal", "resolve"}.issubset(set(events)),
              f"events={sorted(set(events))}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_handle.close()
        tmp.cleanup()

    print("=" * 78)
    print("function-bridge E2E communication test  |  Orca commands invoked: "
          f"{ORCA_COMMANDS}")
    print("=" * 78)
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name:52s} {detail}")
    passed = sum(1 for _, ok, _ in checks if ok)
    print("-" * 78)
    print(f"  {passed}/{len(checks)} checks passed")
    print()
    print("Gaps vs DeepSeek's target acceptance (v1 design, not test failures):")
    gaps = [
        ("prompt submit -> 202 + ack done + log seq grows",
         "v1 refuses submit (not_implemented); needs in-process submit driver"),
        ("real delete -> HTTP 403",
         "v1 returns 202 + failed/needs_human_confirm; semantics blocked, status not aligned"),
        ("unknown extra fields -> 400",
         "v1 ignores extra fields; only unknown action.type returns 400"),
        ("TUI restart journal replay",
         "verified via server restart + same idempotency key; TUI process not exercised"),
    ]
    for target, current in gaps:
        print(f"  - {target}\n      -> {current}")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
