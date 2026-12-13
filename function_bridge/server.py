#!/usr/bin/env python3
"""Minimal local HTTP bridge for cross-agent command exchange.

Security model follows the DeepSeek review:
- bind 127.0.0.1 only
- bearer token required for every request except /health
- all requests are journaled before processing
- two-phase ack: 202 accepted, then GET /ack?id=... for terminal state
- query/status/read are read-only; read returns bounded, decompressed log events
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

try:  # package import (`python -m function_bridge.server`)
    from .submit_driver import DEFAULT_TTL_MS, SubmitDriver, default_inject_dir
    from .read_driver import ReadError, read_session_log
except ImportError:  # direct script execution (`python function_bridge/server.py`)
    from submit_driver import DEFAULT_TTL_MS, SubmitDriver, default_inject_dir
    from read_driver import ReadError, read_session_log

SESSION_ID_RE = re.compile(r"^(?:session-)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
ALLOWED_ACTIONS = {"prompt", "delete_session", "query", "status", "read"}

# --- Backend fuzzy resolution -------------------------------------------------
# Lessons from the 2026-12-09 screen probe (see docs/session-archive-2026-12-09.md):
# a TUI screen is a rolling tail, so it cannot be a routing index (1/10 recall on
# session history), and cross-field token stitching produced a false positive.
# Therefore: score each indexed field INDEPENDENTLY, require literal/token evidence
# inside a single field, and never let a bare sequence ratio pass the threshold.
#
# v2 (2026-12-09, second pass): real DSH sessions have NO meta.json -- the durable
# title lives in storages/session_projcache/sessions/<id>.json. Titles now come
# from a multi-level backend source, and fuzzy evidence covers CJK omission and
# Latin typos without ever manufacturing a candidate from pure similarity.
FIELD_WEIGHTS = {
    "sessionId": 1.0,
    "title": 0.95,
    "slugDecoded": 0.82,
    "slug": 0.80,
    "workspace": 0.70,
}
MIN_SCORE = 0.55          # below this a candidate is noise, not a match
AMBIGUITY_GAP = 0.08      # top1 - top2 smaller than this => human must choose
DEFAULT_LIMIT = 10
TOKEN_SPLIT = re.compile(r"[\s/\\._\-:]+")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
BOX_RE = re.compile(r"[│┌┐└┘─╭╮╰╯▴▾━⌸⛶❯⚓●▐░▒▓]+")
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
SLUG_ESCAPE_RE = re.compile(r"~([0-9a-fA-F]{4})")
CJK_MIN_CHARS = 3          # ignore 1-2 char CJK queries (too broad)
CJK_COVERAGE_MIN = 0.85    # all query chars must appear in ONE field
TOKEN_TYPO_RATIO = 0.86    # Latin token typo tolerance
EVIDENCE_MAX = 0.72        # fuzzy evidence may pass MIN_SCORE, never outrank literal
FIRST_PROMPT_MAX = 60      # truncate first prompt used as a fallback title

try:
    import zstandard as _zstd  # type: ignore  # optional: session-log title fallback
except ImportError:  # pragma: no cover - depends on the host Python
    _zstd = None


def normalize(value: str) -> str:
    """Fold fullwidth forms, path separators, box art and whitespace."""
    text = ANSI_RE.sub(" ", str(value))
    text = unicodedata.normalize("NFKC", text)
    text = BOX_RE.sub(" ", text)
    text = text.replace("\\", "/")
    text = re.sub(r"\s*\n\s*", " ", text)   # rejoin TUI-wrapped lines
    return re.sub(r"\s+", " ", text).strip().lower()


def decode_slug(slug: str) -> str:
    """DSH encodes non-ASCII path chars as ~<utf16 hex4> inside a --wrapped slug."""
    def repl(match: re.Match[str]) -> str:
        try:
            return chr(int(match.group(1), 16))
        except (ValueError, OverflowError):
            return match.group(0)
    return SLUG_ESCAPE_RE.sub(repl, slug).strip("-")


def _cjk_chars(text: str) -> list[str]:
    return [char for char in text if CJK_RE.match(char)]


def score_field(query: str, value: str) -> float:
    """Similarity of one query against ONE indexed field (never stitched).

    Evidence tiers, all confined to a single field:
      1. exact / literal substring            -> 0.78 .. 1.00
      2. ordered token coverage               -> 0.53 .. 0.65
      3. Latin typo-tolerant token coverage  -> up to EVIDENCE_MAX
      4. CJK char coverage (omitted words)   -> up to EVIDENCE_MAX
      5. bare sequence ratio                 -> capped at 0.54 (below MIN_SCORE)
    """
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
    v_tokens = [tok for tok in TOKEN_SPLIT.split(v) if tok]
    if q_tokens:
        covered = sum(1 for tok in q_tokens if tok in v_tokens or any(tok in item for item in v_tokens))
        ratio = covered / len(q_tokens)
        token_score = round(0.35 + 0.30 * ratio, 4) if ratio >= 0.6 else 0.0

        # Latin typos ("Functon bridge" -> "Function bridge"). Still one field.
        # Do NOT return early on partial token coverage: a typo layer can be
        # stronger, and the weighted score of a weak token hit can fall below
        # MIN_SCORE after FIELD_WEIGHTS is applied (real bug found on DSH data).
        def typo_hit(tok: str) -> bool:
            if len(tok) < 4:
                return False
            return any(
                abs(len(item) - len(tok)) <= 2
                and difflib.SequenceMatcher(None, tok, item).ratio() >= TOKEN_TYPO_RATIO
                for item in v_tokens
            )

        typo_ratio = sum(1 for tok in q_tokens if typo_hit(tok)) / len(q_tokens)
        if typo_ratio >= 0.8:
            token_score = max(token_score, round(min(0.55 + 0.17 * typo_ratio, EVIDENCE_MAX), 4))
        if token_score > 0:
            return token_score

    # CJK omission / reordering ("删除咨询" -> "dsh-tui 会话删除机制咨询").
    # No literal substring exists, but every query char is real evidence inside
    # this same field. Requires >=3 CJK chars and >=85% single-field coverage.
    q_cjk = _cjk_chars(q)
    if len(q_cjk) >= CJK_MIN_CHARS:
        v_cjk = set(_cjk_chars(v))
        coverage = sum(1 for char in q_cjk if char in v_cjk) / len(q_cjk)
        if coverage >= CJK_COVERAGE_MIN:
            return round(min(0.55 + 0.17 * coverage, EVIDENCE_MAX), 4)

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
        # Submit delivery goes through dsh-tui's own injection channel
        # (<DATA_DIR>/inject/servers.json + per-session socket). The directory is
        # overridable so tests never touch the real ~/.dsh-tui.
        inject_dir = (
            Path(os.environ["DSH_TUI_INJECT_DIR"])
            if os.environ.get("DSH_TUI_INJECT_DIR")
            else default_inject_dir()
        )
        self.submit_driver = SubmitDriver(
            dsh_home=self.dsh_home,
            queue_dir=self.queue,
            audit=self._audit,
            inject_dir=inject_dir,
        )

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
                projection = self._projection(session_dir.name)
                title, title_source = self._read_title(session_dir, projection)
                cwd = projection.get("cwd")
                bare_id = re.sub(r"^session-", "", session_dir.name, flags=re.I)
                out.append(
                    {
                        "sessionId": session_dir.name,
                        "slug": slug_dir.name,
                        "slugDecoded": decode_slug(slug_dir.name),
                        "workspace": cwd or self._slug_to_path(slug_dir.name),
                        "cwd": cwd,
                        "title": title,
                        "titleSource": title_source,
                        "displayTitle": title or f"untitled-{bare_id[:8]}",
                        "createdAt": datetime.fromtimestamp(stat.st_ctime, timezone.utc).isoformat().replace("+00:00", "Z"),
                        "dir": str(session_dir),
                        "source": "filesystem",
                    }
                )
        return out

    def _projection_dir(self) -> Path:
        return self.dsh_home / "storages" / "session_projcache" / "sessions"

    def _projection(self, session_id: str) -> dict[str, Any]:
        """Read the durable sessions-projection row (title / first prompt / cwd).

        DSH writes one <sessionId>.json per session here. This is the primary
        title source -- the TUI screen and the session directory are NOT.
        """
        base = self._projection_dir()
        names = [session_id]
        bare = re.sub(r"^session-", "", session_id, flags=re.I)
        if bare != session_id:
            names.append(bare)
        for name in names:
            path = base / f"{name}.json"
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            record = data.get("record") or {}
            rows = record.get("rows") or {}
            ident = record.get("identity") or {}
            title_val = (rows.get("title") or {}).get("val")
            title_input = (rows.get("titleInput") or {}).get("val")
            first = None
            if isinstance(title_input, dict) and isinstance(title_input.get("first"), dict):
                first = title_input["first"].get("text")
            cwd = ident.get("cwd")
            return {
                "title": title_val.strip() if isinstance(title_val, str) and title_val.strip() else None,
                "firstPrompt": first.strip() if isinstance(first, str) and first.strip() else None,
                "cwd": cwd.strip() if isinstance(cwd, str) and cwd.strip() else None,
            }
        return {}

    @staticmethod
    def _read_title(session_dir: Path, projection: dict[str, Any]) -> tuple[str | None, str]:
        """Multi-level durable title resolution (DSH guidance, 2026-12-09).

        L1 projection rows.title | L2 rows.titleInput.first | L3 metadata cache
        L4 decompressed session log (needs zstandard) | L5 missing.
        Returns (title, source) so callers can audit where the value came from.
        """
        if projection.get("title"):
            return projection["title"], "projection_title"
        first = projection.get("firstPrompt")
        if first:
            compact = re.sub(r"\s+", " ", first).strip()
            trimmed = compact[:FIRST_PROMPT_MAX]
            suffix = "…" if len(compact) > FIRST_PROMPT_MAX else ""
            return trimmed + suffix, "projection_first_prompt"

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
                        return value.strip(), "metadata_cache"

        from_log = Bridge._title_from_log(session_dir)
        if from_log:
            return from_log, "session_log"
        return None, "missing"

    @staticmethod
    def _title_from_log(session_dir: Path) -> str | None:
        """Optional last resort: decompress the zstd session log for a title event."""
        if _zstd is None:
            return None
        for path in sorted(session_dir.glob("session.*.jsonl*")):
            try:
                raw = path.read_bytes()
                if raw[:4] == b"\x28\xb5\x2f\xfd":
                    raw = _zstd.ZstdDecompressor().decompress(raw, max_output_size=8 * 1024 * 1024)
                lines = raw.decode("utf-8", errors="ignore").splitlines()[-300:]
                for line in reversed(lines):
                    try:
                        event = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(event, dict):
                        continue
                    for key in ("title", "sessionTitle"):
                        value = event.get(key)
                        if isinstance(value, str) and value.strip():
                            return value.strip()
                    payload = event.get("val")
                    if isinstance(payload, str) and event.get("type") in {"title", "session/title"} and payload.strip():
                        return payload.strip()
            except Exception:
                continue
        return None

    @staticmethod
    def _slug_to_path(slug: str) -> str:
        # Best-effort decode for sessions without a projection cwd.
        return decode_slug(slug).replace("__", "/")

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
                # v2: real projection titles are available, so this is no longer
                # a placeholder -- verify it instead of blindly allowing delivery.
                expected = str(target["expectedTitle"])
                actual = rows[0].get("title")
                if not actual or score_field(expected, str(actual)) < MIN_SCORE:
                    return [], "conflict"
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

    def _submit_prompt(self, req: dict[str, Any], row: dict[str, Any],
                       action: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Hand a submit to the dsh-tui injection driver (see submit_driver.py).

        Only `submitState == "submitted"` is a done ack. A queued request keeps
        the legacy `not_implemented` error code -- bridge v1's E2E asserts it
        when no TUI endpoint exists -- while `queued: true` tells the caller the
        prompt is parked and will be drained once the session is bound.
        """
        policy = req.get("policy") or {}
        confirm = action.get("confirm") or {}
        outcome = self.submit_driver.submit(
            request_id=str(req["id"]),
            session_id=str(row["sessionId"]),
            text=str(action.get("text", "")),
            ts=req.get("ts"),
            ttl_ms=policy.get("ttlMs", DEFAULT_TTL_MS),
            require_confirm=bool(policy.get("requireConfirm")),
            human_approved=bool(confirm.get("humanApproved")),
        )
        result = {**outcome, "mode": "submit"}
        result.setdefault("error", None if outcome.get("submitState") == "submitted" else "delivery_failed")
        if outcome.get("submitState") == "submitted":
            return "done", result
        return "failed", result

    def _read_session(self, req: dict[str, Any], rows: list[dict[str, Any]],
                       action: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Read-only window into a durable session log (see read_driver.py).

        The audit line records ids/counts only -- never event text.
        """
        session_id = str(req["target"].get("sessionId")
                         or (rows[0]["sessionId"] if rows else ""))
        if not session_id:
            return "failed", {"error": "bad_request", "message": "read needs a sessionId or a unique resolve"}
        try:
            result = read_session_log(
                self.dsh_home,
                session_id,
                scope=action.get("scope", "messages"),
                types=action.get("types"),
                limit=action.get("limit"),
                offset=action.get("offset"),
                max_bytes=action.get("maxBytes"),
                include_reasoning=bool(action.get("includeReasoning")),
                include_trash=bool(action.get("includeTrash")),
            )
        except ReadError as error:
            return "failed", {"error": error.code, "message": error.message}
        self._audit("read", requestId=req["id"], sessionId=session_id,
                    scope=result["scope"], location=result["location"],
                    returned=result["returned"], matchedEvents=result["matchedEvents"])
        return "done", result

    def process(self, req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        action = req["action"]
        action_type = action["type"]
        rows, error = self._session_rows(req)
        # Trashed sessions are outside sessions(); let the read driver find them.
        if action_type == "read" and error == "not_found" and action.get("includeTrash"):
            error = None
        if error:
            return "failed", {"error": error, "candidates": rows[:10] if error == "ambiguous_target" else None}

        if action_type == "read":
            return self._read_session(req, rows, action)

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
                return self._submit_prompt(req, rows[0], action)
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
        self._drain_pending()
        return 202, ack

    def _drain_pending(self) -> None:
        """Opportunistically deliver prompts queued while their session was parked.

        No daemon thread: each request gives the queue one bounded chance, so a
        submit that arrived before its session was bound lands on a later call.
        """
        try:
            delivered = self.submit_driver.drain()
        except Exception as error:  # never let queue upkeep fail the request
            self._audit("submit_drain_failed", error=str(error))
            return
        for request_id, patch in delivered:
            path = self.outbox / f"{request_id}.json"
            if not path.is_file():
                continue
            try:
                ack = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            result = dict(ack.get("result") or {})
            result.update(patch)
            result["error"] = None
            ack["status"] = "done"
            ack["result"] = result
            ack["error"] = None
            ack["at"] = utc_now()
            self._write_json(path, ack)
            self._audit("submit_ack_updated", requestId=request_id)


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
            self._send(200, {"ok": True, "service": "function-bridge", "at": utc_now(),
                             "submitDriver": {"endpoints": len(self.bridge.submit_driver.endpoints())}})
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
            top = result["candidates"][0] if result["candidates"] else None
            self.bridge._audit(
                "resolve",
                query=str(body.get("query", ""))[:200],
                count=result["count"],
                ambiguous=result["ambiguous"],
                topScore=top["score"] if top else None,
                topMatch=top["matchReason"] if top else None,
                topTitleSource=top.get("titleSource") if top else None,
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
