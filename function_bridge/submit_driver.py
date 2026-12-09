#!/usr/bin/env python3
"""Submit driver: deliver one prompt into a running dsh-tui session.

Why this file exists
--------------------
bridge v1 could journal a draft but never reach a composer. dsh-tui 0.20.2
already ships the delivery channel we need, but it is a *socket*, not a file:

    dsh-tui/lib/types/dsh-adapter/inject-channel.js
      - transport (Windows): \\\\.\\pipe\\dsh-tui-inject-<sessionId>
      - transport (POSIX):   <DATA_DIR>/inject/<sessionId>.sock
      - discovery:           <DATA_DIR>/inject/servers.json
                             [{pid, sessionId, cwd, socketPath, startedAt}]
      - wire format:         newline-delimited JSON, one message per line
          {"type": "prompt.append", "text": "..."}
          {"type": "command.execute", "command": "prompt.submit"}

    dsh-tui/lib/types/dsh-adapter/plugin.js:3323-3351 opens that channel for
    the *bound* session and rebinds on every session switch.

    dsh-tui/lib/types/screens/Chat.js:2164-2190 turns `prompt.append` into
    `promptControllerRef.current.append(text)` and `prompt.submit` into
    `channel.submit(text)` (the same path as pressing Enter), then clears the
    composer. `channel.submit` is declared in adapter/ports/channel-ui.d.ts:528
    and queues through the DSH inbox while a turn is running.

So "submit" is: append one prompt line, then send prompt.submit. Nothing is
simulated at the keyboard level and no dsh-tui patch is required for the
session that is currently bound in a TUI.

Limits that shape the state machine below
-----------------------------------------
* Only the *bound* session has a socket. A parked/background session has no
  endpoint, so its request is journaled and drained later once it is bound.
* The channel has no reply frame. A successful write means "accepted by the
  injection socket"; it does not prove the model saw it.
* `prompt.append` appends to the *live composer*. If the human already had a
  draft, the submitted text is draft+injected. We surface that as
  `mergedWithDraft: "unknown"` instead of pretending otherwise.
* `os.kill(pid, 0)` terminates a process on Windows (it calls
  TerminateProcess), so liveness is never probed that way; a failed connect is
  the only liveness signal we use.
"""
from __future__ import annotations

import json
import os
import re
import socket
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

SESSION_ID_RE = re.compile(
    r"^(?:session-)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.I,
)
WINDOWS_PIPE_PREFIX = "\\\\.\\pipe\\dsh-tui-inject-"
SERVERS_FILE = "servers.json"
SUBMIT_QUEUE_DIR = "submit"

DEFAULT_TTL_MS = 30_000
MIN_TTL_MS = 1_000
MAX_TTL_MS = 600_000

# Real transports. Tests inject a callable with the same signature.
Transport = Callable[[str, "list[str]"], None]


class SubmitError(Exception):
    """A delivery failure that carries the bridge error code."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def utc_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def default_inject_dir() -> Path:
    """`<DATA_DIR>/inject`, honouring the same override dsh-tui supports."""
    override = os.environ.get("DSH_TUI_DATA_DIR")
    base = Path(override) if override else Path.home() / ".dsh-tui"
    return base / "inject"


def socket_path_for(session_id: str) -> str:
    """Mirror inject-channel.js:socketPathFor for discovery-less callers."""
    if os.name == "nt":
        return WINDOWS_PIPE_PREFIX + session_id
    return str(default_inject_dir() / f"{session_id}.sock")


def id_variants(session_id: str) -> list[str]:
    """DSH stores both `<uuid>` and `session-<uuid>` spellings."""
    variants = [session_id]
    if session_id.lower().startswith("session-"):
        variants.append(session_id[8:])
    else:
        variants.append(f"session-{session_id}")
    return variants


@dataclass(frozen=True)
class InjectEndpoint:
    """One live injection endpoint from servers.json."""

    session_id: str
    socket_path: str
    cwd: str
    pid: int | None
    started_at: int | None

    @classmethod
    def from_record(cls, record: Any) -> "InjectEndpoint | None":
        if not isinstance(record, dict):
            return None
        session_id = record.get("sessionId")
        socket_path = record.get("socketPath")
        if not isinstance(session_id, str) or not isinstance(socket_path, str):
            return None
        if socket_path == "":
            return None
        cwd = record.get("cwd") if isinstance(record.get("cwd"), str) else ""
        pid = record.get("pid") if isinstance(record.get("pid"), int) else None
        started = record.get("startedAt") if isinstance(record.get("startedAt"), int) else None
        return cls(session_id=session_id, socket_path=socket_path, cwd=cwd, pid=pid, started_at=started)


def read_endpoints(inject_dir: Path | None = None) -> list[InjectEndpoint]:
    """Read the dsh-tui discovery file; a missing/broken file means no endpoint."""
    path = (inject_dir or default_inject_dir()) / SERVERS_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    endpoints = [InjectEndpoint.from_record(item) for item in raw]
    return [endpoint for endpoint in endpoints if endpoint is not None]


def find_endpoint(endpoints: Iterable[InjectEndpoint], session_id: str) -> InjectEndpoint | None:
    """Exact id match only. Never route by cwd: a wrong session is worse than a queue."""
    wanted = {variant.lower() for variant in id_variants(session_id)}
    for endpoint in endpoints:
        if endpoint.session_id.lower() in wanted:
            return endpoint
    return None


def send_over_socket(socket_path: str, lines: list[str]) -> None:
    """Write NDJSON lines to the dsh-tui injection endpoint (no read-back)."""
    payload = "".join(line + "\n" for line in lines).encode("utf-8")
    if os.name == "nt":
        # Named pipes are opened as files on Windows; O_BINARY keeps the bytes
        # untouched and O_RDWR matches the server's duplex socket.
        flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
        handle = os.open(socket_path, flags)
        try:
            os.write(handle, payload)
        finally:
            os.close(handle)
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3.0)
        client.connect(socket_path)
        client.sendall(payload)


def projection_state(dsh_home: Path, session_id: str) -> dict[str, Any]:
    """Best-effort busy/needs-input probe from the durable session projection.

    dsh-tui writes `storages/session_projcache/sessions/<id>.json`; the rows we
    read are the same ones the TUI session list uses:
      rows.turnBoundary.val.openTurnStartSeq  -> a turn is open (busy)
      rows.userQuestions.val.questions.active -> the human owes an answer
    A missing/stale projection is reported as `unknown`, never as idle-guaranteed.
    """
    base = dsh_home / "storages" / "session_projcache" / "sessions"
    for variant in id_variants(session_id):
        path = base / f"{variant}.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = ((data.get("record") or {}).get("rows") or {})
        turn = ((rows.get("turnBoundary") or {}).get("val") or {})
        questions = ((rows.get("userQuestions") or {}).get("val") or {}).get("questions") or {}
        active = questions.get("active") if isinstance(questions, dict) else None
        title_input = ((rows.get("titleInput") or {}).get("val") or {})
        return {
            "busy": turn.get("openTurnStartSeq") is not None,
            "needsInput": isinstance(active, list) and len(active) > 0,
            "lastSeq": title_input.get("lastSeq"),
            "source": "projection",
        }
    return {"busy": None, "needsInput": None, "lastSeq": None, "source": "unknown"}


def parse_ts_ms(value: Any, fallback_ms: int) -> int:
    """ISO-8601 -> epoch ms; an unparseable timestamp falls back to `now`."""
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str) or value == "":
        return fallback_ms
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return fallback_ms


def clamp_ttl(value: Any) -> int:
    try:
        ttl = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TTL_MS
    return max(MIN_TTL_MS, min(MAX_TTL_MS, ttl))


class SubmitDriver:
    """resolve -> probe -> append/submit state machine with queue + idempotency.

    States (returned as `submitState`):
      submitted   both lines were written to a live injection endpoint
      queued      no endpoint yet (or transient failure); journaled for drain()
      needs_input a pending user question blocks delivery; nothing was sent
      expired     the policy TTL elapsed before delivery
      unavailable no endpoint and queueing disabled
      failed      transport error (see `error`)
    """

    def __init__(
        self,
        dsh_home: Path,
        queue_dir: Path,
        audit: Callable[..., None],
        *,
        inject_dir: Path | None = None,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.dsh_home = Path(dsh_home)
        self.queue_dir = Path(queue_dir) / SUBMIT_QUEUE_DIR
        self.audit = audit
        self.inject_dir = Path(inject_dir) if inject_dir else default_inject_dir()
        self.transport = transport or send_over_socket
        self.clock = clock
        self.queue_dir.mkdir(parents=True, exist_ok=True)

    # -- discovery ---------------------------------------------------------
    def endpoints(self) -> list[InjectEndpoint]:
        return read_endpoints(self.inject_dir)

    # -- queue -------------------------------------------------------------
    def _queue_path(self, session_id: str) -> Path:
        safe = re.sub(r"[^0-9a-zA-Z._-]", "_", session_id)
        return self.queue_dir / f"{safe}.jsonl"

    def _append_queue(self, entry: dict[str, Any]) -> Path:
        path = self._queue_path(str(entry["sessionId"]))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return path

    def _rewrite_queue(self, path: Path, keep: list[dict[str, Any]]) -> None:
        if not keep:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in keep),
            encoding="utf-8",
        )
        temporary.replace(path)

    # -- delivery ----------------------------------------------------------
    def _write(self, endpoint: InjectEndpoint, text: str) -> None:
        self.transport(
            endpoint.socket_path,
            [
                json.dumps({"type": "prompt.append", "text": text}, ensure_ascii=False),
                json.dumps({"type": "command.execute", "command": "prompt.submit"}),
            ],
        )

    def submit(
        self,
        *,
        request_id: str,
        session_id: str,
        text: str,
        ts: Any = None,
        ttl_ms: Any = None,
        require_confirm: bool = False,
        human_approved: bool = False,
        queue_unbound: bool = True,
    ) -> dict[str, Any]:
        started = self.clock()
        phases: list[str] = ["gate"]
        ttl = clamp_ttl(ttl_ms)
        deadline = parse_ts_ms(ts, int(started * 1000)) + ttl
        base: dict[str, Any] = {
            "requestId": request_id,
            "sessionId": session_id,
            "mode": "submit",
            "ttlMs": ttl,
            "deadlineAt": datetime.fromtimestamp(deadline / 1000).astimezone().isoformat(timespec="milliseconds"),
            "phases": phases,
            "mergedWithDraft": "unknown",
        }

        body = text.strip("\x00")
        if body.strip() == "":
            return {**base, "submitState": "failed", "error": "bad_request",
                    "message": "empty prompt", "delivery": "none",
                    "elapsedMs": int((self.clock() - started) * 1000)}

        if require_confirm and not human_approved:
            return {**base, "submitState": "needs_input", "error": "needs_human_confirm",
                    "message": "policy.requireConfirm is set; resend with action.confirm.humanApproved=true",
                    "delivery": "withheld", "elapsedMs": int((self.clock() - started) * 1000)}

        if int(started * 1000) > deadline:
            return {**base, "submitState": "expired", "error": "expired",
                    "message": "ttl elapsed before delivery", "delivery": "none",
                    "elapsedMs": int((self.clock() - started) * 1000)}

        state = projection_state(self.dsh_home, session_id)
        base["sessionState"] = state
        phases.append("probe")

        if state.get("needsInput") is True:
            return {**base, "submitState": "needs_input", "error": "session_needs_input",
                    "message": "the session is waiting on a human answer; delivery withheld",
                    "delivery": "withheld", "elapsedMs": int((self.clock() - started) * 1000)}

        endpoint = find_endpoint(self.endpoints(), session_id)
        if endpoint is None:
            phases.append("resolve_endpoint")
            if queue_unbound:
                path = self._append_queue({
                    "id": request_id,
                    "sessionId": session_id,
                    "text": body,
                    "deadline": deadline,
                    "queuedAt": utc_now(),
                })
                self.audit("submit_queued", requestId=request_id, sessionId=session_id,
                           reason="endpoint_missing", queue=str(path))
                return {**base, "submitState": "queued", "delivery": "queue_journal",
                        "queued": True, "queue": str(path), "error": "not_implemented",
                        "message": "no dsh-tui injection endpoint for this session; "
                                   "queued until it is bound (open it with /resume)",
                        "elapsedMs": int((self.clock() - started) * 1000)}
            return {**base, "submitState": "unavailable", "delivery": "none",
                    "error": "not_implemented",
                    "message": "no dsh-tui injection endpoint for this session",
                    "elapsedMs": int((self.clock() - started) * 1000)}

        phases.append("deliver")
        try:
            self._write(endpoint, body)
        except (OSError, socket.error) as error:
            if queue_unbound:
                path = self._append_queue({
                    "id": request_id,
                    "sessionId": session_id,
                    "text": body,
                    "deadline": deadline,
                    "queuedAt": utc_now(),
                })
                self.audit("submit_queued", requestId=request_id, sessionId=session_id,
                           reason="transport_error", queue=str(path))
                return {**base, "submitState": "queued", "delivery": "queue_journal",
                        "queued": True, "queue": str(path),
                        "endpoint": {"sessionId": endpoint.session_id, "socketPath": endpoint.socket_path},
                        "error": "not_implemented", "message": f"injection write failed: {error}",
                        "elapsedMs": int((self.clock() - started) * 1000)}
            return {**base, "submitState": "failed", "delivery": "none",
                    "error": "delivery_failed", "message": f"injection write failed: {error}",
                    "elapsedMs": int((self.clock() - started) * 1000)}

        phases.append("submitted")
        result = {
            **base,
            "submitState": "submitted",
            "delivery": "inject_channel",
            "endpoint": {"sessionId": endpoint.session_id, "socketPath": endpoint.socket_path,
                         "pid": endpoint.pid},
            "inboxQueued": state.get("busy") is True,
            "elapsedMs": int((self.clock() - started) * 1000),
        }
        self.audit("submit_delivered", requestId=request_id, sessionId=session_id,
                   socket=endpoint.socket_path, busy=state.get("busy"))
        return result

    # -- drain -------------------------------------------------------------
    def drain(self, limit: int = 5) -> list[tuple[str, dict[str, Any]]]:
        """Retry queued submissions whose session is now bound.

        Called opportunistically by the bridge (no daemon thread): a request that
        arrived while its session was parked is delivered on a later call.
        """
        delivered: list[tuple[str, dict[str, Any]]] = []
        now_ms = int(self.clock() * 1000)
        for path in sorted(self.queue_dir.glob("*.jsonl")):
            if len(delivered) >= limit:
                break
            rows: list[dict[str, Any]] = []
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip() == "":
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
            keep: list[dict[str, Any]] = []
            for row in rows:
                if len(delivered) >= limit:
                    keep.append(row)
                    continue
                session_id = str(row.get("sessionId", ""))
                deadline = int(row.get("deadline", 0))
                if deadline and now_ms > deadline:
                    self.audit("submit_expired", requestId=row.get("id"), sessionId=session_id)
                    continue
                state = projection_state(self.dsh_home, session_id)
                if state.get("needsInput") is True:
                    keep.append(row)
                    continue
                endpoint = find_endpoint(self.endpoints(), session_id)
                if endpoint is None:
                    keep.append(row)
                    continue
                try:
                    self._write(endpoint, str(row.get("text", "")))
                except (OSError, socket.error):
                    keep.append(row)
                    continue
                delivered.append((str(row.get("id", "")), {
                    "submitState": "submitted",
                    "delivery": "inject_channel",
                    "endpoint": {"sessionId": endpoint.session_id, "socketPath": endpoint.socket_path},
                    "inboxQueued": state.get("busy") is True,
                    "drainedAt": utc_now(),
                }))
                self.audit("submit_drained", requestId=row.get("id"), sessionId=session_id,
                           socket=endpoint.socket_path)
            self._rewrite_queue(path, keep)
        return delivered