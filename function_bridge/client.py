#!/usr/bin/env python3
"""Tiny CLI client for function-bridge."""
from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def call(base: str, token: str, method: str, path: str, body: Any = None) -> Any:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "function-bridge-client",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        return json.loads(error.read().decode("utf-8"))


def envelope(token: str, agent: str, target: dict[str, Any], action: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
    request_id = f"req-{uuid4().hex}"
    return {
        "version": 1,
        "id": request_id,
        "ts": utc_now(),
        "from": {"agent": agent},
        "auth": {"token": token},
        "target": target,
        "action": action,
        "policy": {
            "dryRun": dry_run,
            "requireConfirm": False,
            "ttlMs": 30000,
            "idempotencyKey": request_id,
        },
        "reply": {"mode": "sync"},
    }


def probe_health(base: str, timeout: float = 1.0) -> dict[str, Any] | None:
    """Unauthenticated /health probe; None when the server is unreachable."""
    try:
        with urllib.request.urlopen(base + "/health", timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException):
        return None


def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def split_base(base: str) -> tuple[str, int]:
    parts = urllib.parse.urlsplit(base)
    return parts.hostname or "127.0.0.1", parts.port or 8765


def is_bridge_health(health: Any) -> bool:
    """True only for a /health object that identifies this bridge service."""
    return isinstance(health, dict) and health.get("service") == "function-bridge"


def resolve_root(args: argparse.Namespace) -> Path:
    """The server defaults to ~/.function-bridge; the shell must lock that same root."""
    value = getattr(args, "root", None) or os.environ.get("FUNCTION_BRIDGE_ROOT")
    return Path(value).expanduser() if value else Path.home() / ".function-bridge"


@contextmanager
def ensure_lock(root: Path, timeout: float) -> Iterator[bool]:
    """Cross-process mutex for `ensure`: hold it across check + spawn + ready wait.

    Without this, concurrent ensures all pass the /health and port checks before any
    of them writes bridge.pid, so each launches a server (and Windows SO_REUSEADDR
    lets several bind the same port). The kernel drops the lock when a process dies.
    """
    root.mkdir(parents=True, exist_ok=True)
    handle = open(root / "ensure.lock", "a+b")
    acquired = False
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        deadline = time.time() + max(0.0, timeout)
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.time() >= deadline:
                    break
                time.sleep(0.1)
        yield acquired
    finally:
        if acquired:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


BREAKAWAY_FROM_JOB = 0x01000000


def lock_path(root: Path) -> Path:
    return root / "bridge.pid"


def read_lock(root: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(lock_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and isinstance(data.get("pid"), int):
        return data
    return None


def write_lock(root: Path, pid: int, port: int) -> None:
    payload = {"pid": pid, "port": port, "startedAt": utc_now()}
    temp = lock_path(root).with_name(f"bridge.pid.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temp, lock_path(root))


def clear_lock(root: Path) -> None:
    try:
        lock_path(root).unlink()
    except OSError:
        pass


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def wait_ready(base: str, timeout: float) -> dict[str, Any] | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        health = probe_health(base)
        if isinstance(health, dict) and health.get("service") == "function-bridge":
            return health
        time.sleep(0.25)
    return None


def resolve_token(args: argparse.Namespace, root: Path | None) -> str | None:
    if args.token:
        return args.token
    candidates: list[Path] = []
    if args.token_file:
        candidates.append(Path(args.token_file))
    if root is not None:
        candidates.append(root / "token.txt")
    for path in candidates:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    return None


def cmd_ensure(args: argparse.Namespace) -> int:
    """Idempotent start: probe, then start detached and wait for readiness.

    A cross-process mutex is held across the health check, spawn, pid-lock
    write and readiness wait so concurrent ensures cannot each start a server.
    """
    host, port = split_base(args.base)
    root = resolve_root(args)
    with ensure_lock(root, max(0.5, float(args.timeout)) + 1.0) as acquired:
        if not acquired:
            print(json.dumps({"result": "timeout", "port": port,
                              "hint": "another ensure is in progress"},
                             ensure_ascii=False), file=sys.stderr)
            return 4
        health = probe_health(args.base)
        lock = read_lock(root)
        if is_bridge_health(health):
            pid = None
            if isinstance(lock, dict) and pid_alive(int(lock.get("pid") or 0)):
                pid = lock["pid"]
            elif isinstance(health.get("pid"), int):
                pid = health["pid"]
            print(json.dumps({"result": "ready", "port": port, "pid": pid,
                              "started": False}, ensure_ascii=False))
            return 0
        if port_open(host, port):
            print(json.dumps({"result": "conflict", "port": port,
                              "hint": "port is served by another process (not function-bridge)"},
                             ensure_ascii=False), file=sys.stderr)
            return 3
        token = resolve_token(args, root)
        if not token:
            print("token required: set FUNCTION_BRIDGE_TOKEN or place token.txt under --root", file=sys.stderr)
            return 2
        if lock is not None:
            if pid_alive(int(lock.get("pid") or 0)):
                health = wait_ready(args.base, args.timeout)
                if is_bridge_health(health):
                    print(json.dumps({"result": "ready", "port": port, "pid": lock["pid"],
                                      "started": False, "source": "pid-lock"}, ensure_ascii=False))
                    return 0
                print(json.dumps({"result": "timeout", "port": port, "pid": lock["pid"],
                                  "hint": "another ensure is still starting (pid lock held)"},
                                 ensure_ascii=False), file=sys.stderr)
                return 4
            clear_lock(root)
        command = [sys.executable, "-m", "function_bridge.server", "--port", str(port)]
        command += ["--root", str(root)]
        command += ["--allow-agents", *args.allow_agents]
        if getattr(args, "exit_when_no_agents", False):
            command.append("--exit-when-no-agents")
        if getattr(args, "no_agent_grace", None) is not None:
            command += ["--no-agent-grace", str(args.no_agent_grace)]
        if getattr(args, "auto_exit_min_uptime", None) is not None:
            command += ["--auto-exit-min-uptime", str(args.auto_exit_min_uptime)]
        if getattr(args, "idle_exit_after", 0.0) and args.idle_exit_after > 0:
            command += ["--idle-exit-after", str(args.idle_exit_after)]
        env = dict(os.environ)
        env["FUNCTION_BRIDGE_TOKEN"] = token
        repo = Path(__file__).resolve().parent.parent
        root.mkdir(parents=True, exist_ok=True)
        out = open(root / "server.out.log", "ab")
        err = open(root / "server.err.log", "ab")
        flags = 0
        if os.name == "nt":
            flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                     | BREAKAWAY_FROM_JOB)
        try:
            try:
                process = subprocess.Popen(command, cwd=str(repo), env=env, stdout=out, stderr=err,
                                           stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
            except OSError:
                # Some hosts disallow breakaway from their job object; retry inside it.
                if flags & BREAKAWAY_FROM_JOB:
                    flags &= ~BREAKAWAY_FROM_JOB
                    process = subprocess.Popen(command, cwd=str(repo), env=env, stdout=out, stderr=err,
                                               stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
                else:
                    raise
        finally:
            out.close()
            err.close()
        write_lock(root, process.pid, port)
        deadline = time.time() + args.timeout
        while time.time() < deadline:
            health = probe_health(args.base)
            if is_bridge_health(health):
                print(json.dumps({"result": "ready", "port": port, "pid": process.pid, "started": True},
                                 ensure_ascii=False))
                return 0
            if process.poll() is not None:
                break
            time.sleep(0.25)
        if process.poll() is not None:
            clear_lock(root)
        print(json.dumps({"result": "timeout", "port": port, "pid": process.pid,
                          "lockHeld": process.poll() is None,
                          "hint": "see server.err.log under --root"}, ensure_ascii=False), file=sys.stderr)
        return 4


def cmd_stop(args: argparse.Namespace) -> int:
    root = resolve_root(args)
    token = resolve_token(args, root)
    if not token:
        print("FUNCTION_BRIDGE_TOKEN is required", file=sys.stderr)
        return 2
    host, port = split_base(args.base)
    try:
        result = call(args.base, token, "POST", "/v2/shutdown", {})
    except (urllib.error.URLError, TimeoutError, OSError):
        result = {"ok": True, "note": "server already unreachable"}
    except ValueError:
        print(json.dumps({"result": "stop-failed", "hint": "port is served by a non-bridge process"},
                         ensure_ascii=False), file=sys.stderr)
        return 5
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        health = probe_health(args.base, timeout=0.5)
        if not is_bridge_health(health) and not port_open(host, port, timeout=0.25):
            clear_lock(root)
            print(json.dumps({"result": "stopped", "shutdown": result}, ensure_ascii=False))
            return 0
        time.sleep(0.25)
    print(json.dumps({"result": "stop-failed", "shutdown": result,
                      "hint": "service or port still present after timeout"}, ensure_ascii=False), file=sys.stderr)
    return 5


def cmd_service_status(args: argparse.Namespace) -> int:
    health = probe_health(args.base)
    running = is_bridge_health(health)
    payload: dict[str, Any] = {"running": running}
    if running:
        payload["health"] = health
        if args.token:
            payload["database"] = call(args.base, args.token, "GET", "/v2/database/status")
    else:
        host, port = split_base(args.base)
        if port_open(host, port, timeout=0.25):
            payload["hint"] = "port is served by a non-bridge process"
            if health is not None:
                payload["health"] = health
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if running else 1

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=os.environ.get("FUNCTION_BRIDGE_URL", "http://127.0.0.1:8765"))
    parser.add_argument("--token", default=os.environ.get("FUNCTION_BRIDGE_TOKEN"))
    parser.add_argument("--agent", default="workbuddy")
    parser.add_argument("--wait", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("health")
    sub.add_parser("db-status")
    sub.add_parser("ingest")
    sub.add_parser("shutdown")
    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--agent", default=None)
    search.add_argument("--limit", type=int, default=20)
    search.add_argument("--redact", action="store_true")
    sub.add_parser("sessions")
    resolve = sub.add_parser("resolve")
    resolve.add_argument("query")
    resolve.add_argument("--workspace")
    resolve.add_argument("--limit", type=int, default=10)
    status = sub.add_parser("status")
    status.add_argument("session_id")
    query = sub.add_parser("query")
    query.add_argument("text")
    query.add_argument("--limit", type=int, default=10)
    prompt = sub.add_parser("prompt")
    prompt.add_argument("session_id")
    prompt.add_argument("text")
    prompt.add_argument("--mode", choices=["draft", "queue", "submit"], default="draft")
    prompt.add_argument("--ttl-ms", type=int, default=None,
                        help="policy.ttlMs override (submit needs a long ttl; server caps at 10 min)")
    read = sub.add_parser("read")
    read.add_argument("session_id")
    read.add_argument("--scope", choices=["messages", "events", "summary"], default="messages")
    read.add_argument("--limit", type=int, default=50)
    read.add_argument("--offset", type=int, default=0)
    read.add_argument("--max-bytes", type=int, default=262144)
    read.add_argument("--types", help="comma-separated event types (overrides --scope)")
    read.add_argument("--include-reasoning", action="store_true")
    read.add_argument("--include-trash", action="store_true")
    delete = sub.add_parser("delete-dry-run")
    delete.add_argument("session_id")
    ensure = sub.add_parser("ensure", help="idempotent start: probe, start detached, wait for readiness")
    ensure.add_argument("--root")
    ensure.add_argument("--token-file")
    ensure.add_argument("--timeout", type=float, default=5.0)
    ensure.add_argument("--allow-agents", nargs="*",
                        default=["dsh", "trae", "workbuddy", "codebuddy", "orca"])
    ensure.add_argument("--exit-when-no-agents", action="store_true",
                        help="enable the server's no-agent auto-exit (use for long-lived shells)")
    ensure.add_argument("--no-agent-grace", type=float, default=None)
    ensure.add_argument("--auto-exit-min-uptime", type=float, default=None)
    ensure.add_argument("--idle-exit-after", type=float, default=0.0)
    stop = sub.add_parser("stop", help="graceful shutdown and wait until /health is gone")
    stop.add_argument("--root")
    stop.add_argument("--token-file")
    stop.add_argument("--timeout", type=float, default=8.0)
    sub.add_parser("service-status", help="probe /health without a token; exit 1 when down")

    # Accept --wait either before or after the subcommand. SUPPRESS prevents a
    # sub-parser default from overwriting a value already set by the root parser.
    for subparser in sub.choices.values():
        subparser.add_argument("--wait", action="store_true", default=argparse.SUPPRESS)

    args = parser.parse_args()
    if args.command == "ensure":
        return cmd_ensure(args)
    if args.command == "stop":
        return cmd_stop(args)
    if args.command == "service-status":
        return cmd_service_status(args)
    if args.command != "health" and not args.token:
        print("FUNCTION_BRIDGE_TOKEN is required", file=os.sys.stderr)
        return 2

    if args.command == "health":
        result = call(args.base, args.token or "", "GET", "/health")
        dbinfo = result.get("database") if isinstance(result, dict) else None
        if isinstance(dbinfo, dict) and dbinfo.get("enabled") and dbinfo.get("stale"):
            print(f"WARNING: database is stale — {dbinfo.get('staleHint')}", file=os.sys.stderr)
    elif args.command == "db-status":
        result = call(args.base, args.token, "GET", "/v2/database/status")
        if isinstance(result, dict) and result.get("stale"):
            print(f"WARNING: database is stale — {result.get('staleHint')}", file=os.sys.stderr)
    elif args.command == "search":
        body: dict[str, Any] = {"query": args.query, "limit": args.limit}
        if args.agent:
            body["agent"] = args.agent
        if args.redact:
            body["redact"] = True
        result = call(args.base, args.token, "POST", "/v2/search", body)
        if isinstance(result, dict) and result.get("databaseStale"):
            print(f"WARNING: database is stale — {result.get('staleHint')}", file=os.sys.stderr)
    elif args.command == "ingest":
        result = call(args.base, args.token, "POST", "/v2/database/ingest", {})
    elif args.command == "shutdown":
        result = call(args.base, args.token, "POST", "/v2/shutdown", {})
    elif args.command == "sessions":
        result = call(args.base, args.token, "GET", "/sessions")
    elif args.command == "resolve":
        result = call(args.base, args.token, "POST", "/resolve",
                      {"query": args.query, "workspace": args.workspace, "limit": args.limit})
    else:
        if args.command == "status":
            target = {"kind": "session", "sessionId": args.session_id}
            action = {"type": "status", "sessionId": args.session_id, "fields": ["state", "workspace", "title"]}
        elif args.command == "query":
            target = {"kind": "any", "query": args.text}
            action = {"type": "query", "query": {"text": args.text, "scope": "workspace", "limit": args.limit}}
        elif args.command == "prompt":
            target = {"kind": "session", "sessionId": args.session_id}
            action = {"type": "prompt", "text": args.text, "mode": args.mode, "waitForIdle": True}
        elif args.command == "read":
            target = {"kind": "session", "sessionId": args.session_id}
            action = {"type": "read", "scope": args.scope, "limit": args.limit,
                      "offset": args.offset, "maxBytes": args.max_bytes,
                      "includeReasoning": args.include_reasoning,
                      "includeTrash": args.include_trash}
            if args.types:
                action["types"] = [item.strip() for item in args.types.split(",") if item.strip()]
        else:
            target = {"kind": "session", "sessionId": args.session_id}
            action = {"type": "delete_session", "sessionId": args.session_id, "intent": "trash", "dryRun": True}
        request = envelope(args.token, args.agent, target, action, dry_run=args.command == "delete-dry-run")
        if args.command == "prompt" and args.ttl_ms:
            request["policy"]["ttlMs"] = args.ttl_ms
        result = call(args.base, args.token, "POST", "/request", request)
        if args.wait and isinstance(result, dict) and result.get("id"):
            for _ in range(30):
                terminal = call(args.base, args.token, "GET", f"/ack?id={result['id']}")
                if terminal.get("status") in {"done", "failed", "denied", "conflict", "expired"}:
                    result = terminal
                    break
                time.sleep(0.5)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
