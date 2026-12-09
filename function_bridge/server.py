#!/usr/bin/env python3
"""Minimal local HTTP bridge for cross-agent command exchange.

Security model follows the DeepSeek review:
- bind 127.0.0.1 only
- bearer token required for every request except /health
- all requests are journaled before processing
- two-phase ack: 202 accepted, then GET /ack?id=... for terminal state
- query/status are read-only
- prompt/draft is queued to disk; submit requires an explicit downstream driver
- delete_session only supports dryRun; real trash/purge is intentionally denied
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

SESSION_ID_RE = re.compile(r"^(?:session-)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
ALLOWED_ACTIONS = {"prompt", "delete_session", "query", "status"}

# --- Backend fuzzy resolution -------------------------------------------------
# Lessons from the 2026-12-09 screen probe (see docs/session-archive-2026-12-09.md):
# a TUI screen is a rolling tail, so it cannot be a routing index (1/10 recall on
# session history), and cross-field token stitching produced a false positive.
# Therefore: score each indexed field INDEPENDENTLY, require literal/token evidence
# inside a single field, and never let a bare sequence ratio pass the threshold.
FIELD_WEIGHTS = {"sessionId": 1.0, "title": 0.95, "slug": 0.80, "workspace": 0.70}
MIN_SCORE = 0.55          # below this a candidate is noise, not a match
AMBIGUITY_GAP = 0.08      # top1 - top2 smaller than this => human must choose
DEFAULT_LIMIT = 10
TOKEN_SPLIT = re.compile(r"[\s/\\._\-:]+")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
BOX_RE = re.compile(r"[│┌┐└┘─╭╮╰╯▴▾━⌸⛶❯⚓●▐░▒▓]+")


def normalize(value: str) -> str:
    """Fold fullwidth forms, path separators, box art and whitespace."""
    text = ANSI_RE.sub(" ", str(value))
    text = unicodedata.normalize("NFKC", text)
    text = BOX_RE.sub(" ", text)
    text = text.replace("\\", "/")
    text = re.sub(r"\s*\n\s*", " ", text)   # rejoin TUI-wrapped lines
    return re.sub(r"\s+", " ", text).strip().lower()


def score_field(query: str, value: str) -> float:
    """Similarity of one query against ONE indexed field (never stitched)."""
    q, v = normalize(query), normalize(value)
    if not q or not v:
        return 0.0
    if q == v:
        return 1.0
    if q in v:
        # literal substring; earlier position and tighter coverage score higher
        position = v.find(q) / max(len(v), 1)
        coverage = len(q) / max(len(v), 1)
        return round(0.78 + 0.15 * (1 - position) + 0.07 * min(coverage, 1.0), 4)
    q_tokens = [tok for tok in TOKEN_SPLIT.split(q) if len(tok) > 1]
    if q_tokens:
        v_tokens = [tok for tok in TOKEN_SPLIT.split(v) if tok]
        covered = sum(1 for tok in q_tokens if tok in v_tokens or any(tok in item for item in v_tokens))
        ratio = covered / len(q_tokens)
        if ratio >= 0.6:
            return round(0.35 + 0.30 * ratio, 4)   # 0.53 .. 0.65 max
    # pure similarity is capped BELOW MIN_SCORE: it can break ties but never
    # manufacture a candidate on its own (screen probe false-positive fix).
    return round(min(difflib.SequenceMatcher(None, q, v[:400]).ratio(), 0.54), 4)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class Bridge:
    def __init__(self, root: Path, dsh_home: Path, token: str) -> None:
        self.root = root
        self.dsh_home = dsh_home
        self.token = token
        self.inbox = root / "inbox"
        self.outbox = root / "outbox"
        self.queue = root / "queue"
        self.audit = root / "audit.jsonl"
        for directory in (self.inbox, self.outbox, self.queue):
            directory.mkdir(parents=True, exist_ok=True)

    def _write_json(self, path: Path, value: Any) -> None:
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

    def _audit(self, event: str, **fields: Any) -> None:
        row = {"at": utc_now(), "event": event, **fields}
        with self.audit.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    def sessions(self) -> list[dict[str, Any]]:
        root = self.dsh_home / "sessions"
        out: list[dict[str, Any]] = []
        if not root.is_dir():
            return out
        for slug_dir in sorted(root.iterdir()):
            if not slug_dir.is_dir():
                continue
            for session_dir in sorted(slug_dir.iterdir()):
                if not session_dir.is_dir() or not SESSION_ID_RE.fullmatch(session_dir.name):
                    continue
                has_log = any(
                    re.match(r"^session\..*\.jsonl", item.name)
                    for item in session_dir.iterdir()
                )
                if not has_log:
                    continue
                stat = session_dir.stat()
                out.append(
                    {
                        "sessionId": session_dir.name,
                        "slug": slug_dir.name,
                        "workspace": self._slug_to_path(slug_dir.name),
                        "title": self._read_title(session_dir),
                        "createdAt": datetime.fromtimestamp(stat.st_ctime, timezone.utc).isoformat().replace("+00:00", "Z"),
                        "dir": str(session_dir),
                        "source": "filesystem",
                    }
                )
        return out

    @staticmethod
    def _read_title(session_dir: Path) -> str | None:
        """Read a human title from backend metadata when present.

        The screen is a rolling tail and cannot serve as an index, so any
        searchable title must come from durable, on-disk session metadata.
        """
        candidates = ["meta.json", "manifest.json", "session.json", "metadata.json"]
        candidates += sorted(p.name for p in session_dir.glob("*.meta.json"))
        for name in candidates:
            path = session_dir / name
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(data, dict):
                for key in ("title", "sessionTitle", "name", "subject"):
                    value = data.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
        return None

    @staticmethod
    def _slug_to_path(slug: str) -> str:
        # DSH session slugs encode the workspace path. Keep this best-effort;
        # callers must supply workspaceSlug for exact routing.
        return slug.replace("__", "/")

    def resolve(self, query: str, workspace: str | None = None, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
        """Resolve a fuzzy name against durable backend session metadata.

        Never uses the TUI screen as an index. An exact/prefix sessionId hit is
        returned alone (the only auto-delivery key); everything else is a ranked
        candidate list that the caller must confirm before sending.
        """
        raw = str(query or "").strip()
        rows = self.sessions()
        if workspace:
            needle_ws = normalize(workspace)
            rows = [
                row for row in rows
                if needle_ws in normalize(row["workspace"]) or needle_ws in normalize(row["slug"])
            ]
        if not raw:
            return {"query": raw, "candidates": [], "ambiguous": False, "count": 0,
                    "returned": 0, "minScore": MIN_SCORE, "source": "filesystem",
                    "reason": "empty_query"}

        # 1) sessionId is the unique delivery key. Unique hit => safe to route.
        id_needle = re.sub(r"^session-", "", normalize(raw))
        if len(id_needle) >= 8 and re.fullmatch(r"[0-9a-f-]+", id_needle):
            exact = [
                row for row in rows
                if re.sub(r"^session-", "", normalize(row["sessionId"])).startswith(id_needle)
            ]
            if len(exact) == 1:
                hit = {**exact[0], "score": 1.0, "matchReason": "session_id_exact",
                       "scoreBreakdown": {"sessionId": 1.0}}
                return {"query": raw, "candidates": [hit], "ambiguous": False,
                        "count": 1, "returned": 1, "topGap": 1.0,
                        "minScore": MIN_SCORE, "source": "filesystem",
                        "reason": "session_id_exact"}

        # 2) Weighted per-field scoring; tokens are never stitched across fields.
        scored: list[dict[str, Any]] = []
        for row in rows:
            breakdown: dict[str, float] = {}
            best_field, best_score = "", 0.0
            for field, weight in FIELD_WEIGHTS.items():
                value = row.get(field)
                if not value:
                    continue
                value_score = score_field(raw, str(value)) * weight
                breakdown[field] = round(value_score, 4)
                if value_score > best_score:
                    best_field, best_score = field, value_score
            if best_score < MIN_SCORE:
                continue
            scored.append({
                **row,
                "score": round(best_score, 4),
                "matchReason": f"{best_field}:{'literal' if breakdown[best_field] >= 0.78 else 'token'}",
                "scoreBreakdown": breakdown,
            })

        scored.sort(key=lambda row: (-row["score"], row["sessionId"]))
        top_gap = scored[0]["score"] - scored[1]["score"] if len(scored) > 1 else 1.0
        strong = sum(1 for row in scored if row["score"] >= 0.90)
        ambiguous = len(scored) > 1 and (top_gap < AMBIGUITY_GAP or strong > 1)
        limited = scored[:max(1, min(limit, 100))]
        return {"query": raw, "candidates": limited, "ambiguous": ambiguous,
                "count": len(scored), "returned": len(limited),
                "topGap": round(top_gap, 4), "minScore": MIN_SCORE,
                "source": "filesystem", "reason": "weighted_fields"}

    def validate(self, req: Any) -> str | None:
        if not isinstance(req, dict):
            return "body must be an object"
        if req.get("version") != 1:
            return "version must be 1"
        for key in ("id", "ts", "from", "auth", "target", "action", "policy"):
            if key not in req:
                return f"missing field: {key}"
        if not isinstance(req["from"], dict) or not req["from"].get("agent"):
            return "from.agent is required"
        target = req["target"]
        if not isinstance(target, dict) or target.get("kind") not in {"session", "new", "any"}:
            return "target.kind must be session|new|any"
        action = req["action"]
        if not isinstance(action, dict) or action.get("type") not in ALLOWED_ACTIONS:
            return "unknown action type"
        policy = req["policy"]
        if not isinstance(policy, dict) or not policy.get("idempotencyKey"):
            return "policy.idempotencyKey is required"
        if target["kind"] in {"session", "any"} and target.get("sessionId") and not SESSION_ID_RE.fullmatch(str(target["sessionId"])):
            return "invalid sessionId"
        if target["kind"] == "new" and not target.get("workspace"):
            return "workspace is required for target.kind=new"
        return None

    def _session_rows(self, req: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        target = req["target"]
        if target["kind"] == "session":
            rows = [row for row in self.sessions() if row["sessionId"] == target["sessionId"]]
            if not rows:
                return [], "not_found"
            if target.get("expectedTitle"):
                # Titles are not always available from the filesystem fallback.
                return rows, None
            if target.get("workspaceSlug") and target["workspaceSlug"] not in rows[0]["slug"]:
                return [], "conflict"
            return rows, None
        if target["kind"] == "new":
            return [], None
        result = self.resolve(str(target.get("query", "")))
        if result["count"] == 0:
            return [], "not_found"
        if result["count"] > 1 or result["ambiguous"]:
            return result["candidates"], "ambiguous_target"
        return result["candidates"], None

    def process(self, req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        action = req["action"]
        action_type = action["type"]
        rows, error = self._session_rows(req)
        if error:
            return "failed", {"error": error, "candidates": rows[:10] if error == "ambiguous_target" else None}

        if action_type == "query":
            query = action.get("query", {})
            try:
                query_limit = int(query.get("limit", DEFAULT_LIMIT))
            except (TypeError, ValueError):
                query_limit = DEFAULT_LIMIT
            result = self.resolve(str(query.get("text", "")), query.get("workspace"), query_limit)
            return "done", {"candidates": result["candidates"],
                            "ambiguous": result["ambiguous"],
                            "count": result["count"], "reason": result["reason"]}

        if action_type == "status":
            target = req["target"]
            selected = rows[0] if rows else None
            if target["kind"] == "new":
                return "done", {"state": "not_created", "message": "new-session requests require human confirmation"}
            if not selected:
                return "failed", {"error": "not_found"}
            fields = action.get("fields") or ["state", "workspace", "title"]
            result = {field: selected.get(field) for field in fields}
            result["state"] = "filesystem_indexed"
            return "done", result

        if action_type == "prompt":
            if req["target"]["kind"] == "new":
                return "failed", {"error": "needs_human_confirm", "message": "new session creation is not automatic"}
            mode = action.get("mode", "draft")
            if mode == "submit":
                return "failed", {"error": "not_implemented", "message": "submit requires a downstream TUI driver"}
            payload = {
                "id": req["id"],
                "at": utc_now(),
                "from": req["from"],
                "target": req["target"],
                "text": action.get("text", ""),
                "mode": mode,
            }
            session_id = rows[0]["sessionId"]
            path = self.queue / f"{session_id}.jsonl"
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
            return "done", {"delivery": "journal_only", "queue": str(path), "mode": mode}

        if action_type == "delete_session":
            if not action.get("dryRun"):
                return "failed", {"error": "needs_human_confirm", "message": "real trash/purge is disabled in bridge v1"}
            target_id = action.get("sessionId") or req["target"].get("sessionId")
            if target_id and not SESSION_ID_RE.fullmatch(str(target_id)):
                return "failed", {"error": "bad_request", "message": "invalid sessionId"}
            session_dirs: list[str] = []
            if target_id:
                for row in self.sessions():
                    if row["sessionId"] == target_id:
                        session_dirs.append(row["dir"])
            trash_root = self.dsh_home / "trash"
            trash_entries = []
            if target_id and trash_root.is_dir():
                for entry in sorted(trash_root.iterdir()):
                    if entry.is_dir() and str(target_id) in entry.name:
                        trash_entries.append(str(entry))
            return "done", {
                "dryRun": True,
                "sessionId": target_id,
                "sessionDirs": session_dirs,
                "trashEntries": trash_entries,
                "mutated": False,
            }

        return "failed", {"error": "internal", "message": "unhandled action"}

    def accept(self, req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        request_id = str(req["id"])
        inbox_path = self.inbox / f"{request_id}.json"
        outbox_path = self.outbox / f"{request_id}.json"
        if outbox_path.exists():
            return 202, json.loads(outbox_path.read_text(encoding="utf-8"))

        self._write_json(inbox_path, req)
        self._audit("accepted", requestId=request_id, fromAgent=req["from"].get("agent"), action=req["action"].get("type"))
        status, result = self.process(req)
        ack = {
            "version": 1,
            "id": request_id,
            "ackId": f"ack-{uuid.uuid4().hex}",
            "status": status,
            "at": utc_now(),
            "target": {"sessionId": req["target"].get("sessionId"), "resolvedFrom": req["target"].get("kind")},
            "result": result,
            "error": None if status == "done" else result.get("error"),
            "executor": {"sessionId": None, "pid": None},
            "audit": {"durationMs": 0},
        }
        self._write_json(outbox_path, ack)
        self._audit("terminal", requestId=request_id, status=status)
        return 202, ack


class Handler(BaseHTTPRequestHandler):
    bridge: Bridge

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        return header == f"Bearer {self.bridge.token}" or self.headers.get("X-Function-Token") == self.bridge.token

    def _json_body(self) -> Any:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return None

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send(200, {"ok": True, "service": "function-bridge", "at": utc_now()})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if parsed.path == "/ack":
            request_id = parse_qs(parsed.query).get("id", [None])[0]
            if not request_id:
                self._send(400, {"error": "id required"})
                return
            path = self.bridge.outbox / f"{request_id}.json"
            if not path.exists():
                self._send(404, {"error": "not_found"})
                return
            self._send(200, json.loads(path.read_text(encoding="utf-8")))
            return
        if parsed.path == "/sessions":
            self._send(200, {"sessions": self.bridge.sessions()})
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if parsed.path == "/resolve":
            body = self._json_body() or {}
            try:
                limit = int(body.get("limit", DEFAULT_LIMIT))
            except (TypeError, ValueError):
                limit = DEFAULT_LIMIT
            result = self.bridge.resolve(str(body.get("query", "")), body.get("workspace"), limit)
            self.bridge._audit(
                "resolve",
                query=str(body.get("query", ""))[:200],
                count=result["count"],
                ambiguous=result["ambiguous"],
                topScore=result["candidates"][0]["score"] if result["candidates"] else None,
                reason=result["reason"],
            )
            self._send(200, result)
            return
        if parsed.path == "/request":
            body = self._json_body()
            error = self.bridge.validate(body)
            if error:
                self._send(400, {"error": "bad_request", "message": error})
                return
            code, ack = self.bridge.accept(body)
            self._send(code, ack)
            return
        self._send(404, {"error": "not_found"})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--root", type=Path, default=Path.home() / ".function-bridge")
    parser.add_argument("--dsh-home", type=Path, default=Path(os.environ.get("DSH_HOME", Path.home() / ".dsh")))
    args = parser.parse_args()

    token = os.environ.get("FUNCTION_BRIDGE_TOKEN")
    if not token:
        print("FUNCTION_BRIDGE_TOKEN is required", file=os.sys.stderr)
        return 2

    bridge = Bridge(args.root, args.dsh_home, token)
    Handler.bridge = bridge
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"function-bridge listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
