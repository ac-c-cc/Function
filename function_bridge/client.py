#!/usr/bin/env python3
"""Tiny CLI client for function-bridge."""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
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

    # Accept --wait either before or after the subcommand. SUPPRESS prevents a
    # sub-parser default from overwriting a value already set by the root parser.
    for subparser in sub.choices.values():
        subparser.add_argument("--wait", action="store_true", default=argparse.SUPPRESS)

    args = parser.parse_args()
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
