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
import atexit
import base64
import difflib
import multiprocessing
import hashlib
import hmac
import json
import os
import re
import signal
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, urlparse

try:  # package import (`python -m function_bridge.server`)
    from .submit_driver import DEFAULT_TTL_MS, SubmitDriver, default_inject_dir
    from .read_driver import ReadError, find_log, read_session_log
    from .session_index import (
        AGENT_IDS, SessionIndex, canonical_id, fidelity_rank, id_matches,
    )
    from .local_db import (
        DEFAULT_CACHE_MAX_EVENTS, DEFAULT_MIN_INTERVAL, DEFAULT_REARM_GRACE,
        DEFAULT_TICK,
        AgentLaunchWatcher, LocalDatabase, collect_events, default_database_root,
        normalise_event, _merge_parts_by_time, collect_tail_events,
        agent_pids, process_snapshot,
    )
    from .trae_cloud import sync_trae_cloud
    from .workbuddy_cloud import sync_workbuddy_cloud
    from .redact import redact_events, redact_text
    from .recall import build_recall_query, clean_recall_text, clip_query_text, recall
    from .local_db import (
        DEFAULT_DSH_CACHE_MAX_EVENTS, DEFAULT_LOG_MAX_BYTES,
        DEFAULT_STALE_AFTER, rotate_log_if_needed,
    )
except ImportError:  # direct script execution (`python function_bridge/server.py`)
    from submit_driver import DEFAULT_TTL_MS, SubmitDriver, default_inject_dir
    from read_driver import ReadError, find_log, read_session_log
    from session_index import (
        AGENT_IDS, SessionIndex, canonical_id, fidelity_rank, id_matches,
    )
    from local_db import (
        DEFAULT_CACHE_MAX_EVENTS, DEFAULT_MIN_INTERVAL, DEFAULT_REARM_GRACE,
        DEFAULT_TICK,
        AgentLaunchWatcher, LocalDatabase, collect_events, default_database_root,
        normalise_event, _merge_parts_by_time, collect_tail_events,
        agent_pids, process_snapshot,
    )
    from trae_cloud import sync_trae_cloud
    from workbuddy_cloud import sync_workbuddy_cloud
    from redact import redact_events, redact_text
    from recall import build_recall_query, clean_recall_text, clip_query_text, recall
    from local_db import (
        DEFAULT_DSH_CACHE_MAX_EVENTS, DEFAULT_LOG_MAX_BYTES,
        DEFAULT_STALE_AFTER, rotate_log_if_needed,
    )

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


def _snapshot_id(*parts: Any) -> str:
    payload = "\x1f".join(str(part) for part in parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _encode_cursor(snapshot_id: str, offset: int, order: str) -> str:
    payload = {"v": 1, "snapshot": snapshot_id, "offset": int(offset), "order": order}
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(token: Any) -> dict[str, Any] | None:
    if not isinstance(token, str) or not token:
        return None
    try:
        padded = token + "=" * (-len(token) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return None
    snapshot = payload.get("snapshot")
    offset = payload.get("offset")
    order = payload.get("order")
    if (not isinstance(snapshot, str) or not isinstance(offset, int)
            or offset < 0 or order not in {"head", "tail"}):
        return None
    return payload


# ---- recall worker pool ----------------------------------------------------
# /v2/recall is CPU-bound (tokenisation/ranking/snippet scanning) and the HTTP
# server is threaded; without separate processes concurrent recalls serialise
# on the GIL. A small spawn pool gives true parallel recall. The pool is
# created lazily by the first recall and torn down at exit.
_RECALL_POOL: Any = None
_RECALL_POOL_LOCK = threading.Lock()
# Per-worker cache: (database_root, index_root, dsh_home) -> (meta stamp, db).
# The LocalDatabase/SessionIndex objects are reused across tasks, but the
# metadata stamp (meta.json/manifest mtime+size) is checked on every task so
# new/updated sessions rebuild the cached index instead of serving stale
# titles, timestamps or coverage counts.
_RECALL_WORKER_DBS: dict[tuple[str, str, str], tuple[tuple[Any, ...], Any]] = {}


def _recall_workers() -> int:
    workers = int(os.environ.get("FUNCTION_BRIDGE_RECALL_WORKERS", "0") or 0)
    return workers if workers > 0 else min(8, os.cpu_count() or 4)


def _recall_meta_stamp(database_root: str) -> tuple[Any, ...]:
    root = Path(database_root)
    paths = [root / "manifest.json"]
    paths.extend(root / agent / "meta.json" for agent in AGENT_IDS)
    stamp: list[Any] = []
    for path in paths:
        try:
            stat = path.stat()
            stamp.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            stamp.append((str(path), 0, 0))
    return tuple(stamp)


def _recall_worker_db(database_root: str, index_root: str, dsh_home: str) -> Any:
    key = (database_root, index_root, dsh_home)
    stamp = _recall_meta_stamp(database_root)
    cached = _RECALL_WORKER_DBS.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    index = SessionIndex(Path(index_root), Path(dsh_home))
    db = LocalDatabase(Path(database_root), index)
    db.load_into_index()
    _RECALL_WORKER_DBS[key] = (stamp, db)
    if len(_RECALL_WORKER_DBS) > 4:
        _RECALL_WORKER_DBS.pop(next(iter(_RECALL_WORKER_DBS)))
    return db


def _recall_worker_init(database_root: str, index_root: str, dsh_home: str) -> None:
    """Create the cached DB/index and load session bodies once per worker."""
    try:
        db = _recall_worker_db(database_root, index_root, dsh_home)
        db.preload_search_bodies()
    except Exception:
        # Never let warm-cache failure kill a worker; _recall_worker will
        # lazily create the DB on its first task instead.
        pass


def _recall_worker(database_root: str, index_root: str, dsh_home: str,
                   query_text: str, agents: list[str], exclude: list[str] | None,
                   limit: int, max_snippet_chars: int, redact: bool,
                   query_source: str, events_used: int,
                   warnings: list[str]) -> dict[str, Any]:
    db = _recall_worker_db(database_root, index_root, dsh_home)
    if not getattr(db, "_search_doc_cache", None):
        try:
            db.preload_search_bodies()
        except Exception:
            pass
    return recall(
        db, query_text, agents=agents,
        exclude=tuple(exclude) if exclude else None,
        limit=limit, max_snippet_chars=max_snippet_chars, redact=redact,
        query_source=query_source, events_used=events_used,
        warnings=warnings)


def _warm_recall_worker(_index: int) -> int:
    # Sleeping keeps each warm task queued long enough for the scheduler to
    # hand one to every freshly spawned worker; the import/startup cost is
    # what we want to pay before the first real recall arrives.
    time.sleep(0.05)
    return os.getpid()


def _warm_recall_pool(database_root: str, index_root: str, dsh_home: str) -> None:
    pool = _get_recall_pool(database_root, index_root, dsh_home)
    if pool is None:
        return
    try:
        list(pool.map(_warm_recall_worker, range(max(1, _recall_workers()))))
    except Exception:
        pass


def _start_recall_pool_warmup(database_root: str | None = None,
                              index_root: str | None = None,
                              dsh_home: str | None = None) -> None:
    if os.environ.get("FUNCTION_BRIDGE_NO_RECALL_POOL") == "1":
        return
    if not database_root or not index_root or not dsh_home:
        return
    threading.Thread(target=_warm_recall_pool, name="recall-pool-warmup",
                     args=(database_root, index_root, dsh_home),
                     daemon=True).start()


def _close_recall_pool() -> None:
    global _RECALL_POOL
    pool = _RECALL_POOL
    _RECALL_POOL = None
    if pool is not None:
        try:
            pool.terminate()
            pool.join()
        except Exception:
            pass


def _get_recall_pool(database_root: str | None = None,
                     index_root: str | None = None,
                     dsh_home: str | None = None) -> Any:
    global _RECALL_POOL
    if os.environ.get("FUNCTION_BRIDGE_NO_RECALL_POOL") == "1":
        return None
    if _RECALL_POOL is not None:
        return _RECALL_POOL
    with _RECALL_POOL_LOCK:
        if _RECALL_POOL is None:
            try:
                workers = _recall_workers()
                ctx = multiprocessing.get_context("spawn")
                kwargs: dict[str, Any] = {}
                if database_root and index_root and dsh_home:
                    kwargs = {
                        "initializer": _recall_worker_init,
                        "initargs": (database_root, index_root, dsh_home),
                    }
                _RECALL_POOL = ctx.Pool(processes=max(1, workers), **kwargs)
                atexit.register(_close_recall_pool)
            except Exception:
                _RECALL_POOL = None
        return _RECALL_POOL


class Bridge:
    def __init__(self, root: Path, dsh_home: Path, token: str, *,
                 session_index: SessionIndex | None = None,
                 allowed_agents: Iterable[str] | None = None,
                 read_only_token: str | None = None,
                 local_db: LocalDatabase | None = None,
                 agent_tokens: dict[str, str] | None = None) -> None:
        """v1 signature is unchanged: all new arguments are optional.

        ``session_index`` enables the cross-agent metadata layer; without it
        every v1 endpoint behaves exactly as before. ``allowed_agents`` is a
        per-agent allowlist (default: DSH only) so a single token can no longer
        read all five agent histories by default. ``read_only_token`` is a
        separate credential that grants read/query but never prompt/submit.
        ``local_db`` is the classified folder database: reads prefer it and
        may write back on a miss; bulk updates happen on agent launch.
        """
        self.root = root
        self.dsh_home = dsh_home
        self.token = token
        self.inbox = root / "inbox"
        self.outbox = root / "outbox"
        self.queue = root / "queue"
        self.audit = root / "audit.jsonl"
        self.index = session_index
        self.db = local_db
        self.allowed_agents = frozenset(allowed_agents) if allowed_agents is not None else frozenset({"dsh"})
        self.read_only_token = read_only_token
        # Optional per-agent read-only tokens (env FUNCTION_BRIDGE_AGENT_TOKENS):
        # {agent: token} so a caller can read exactly one agent's history.
        self.agent_tokens: dict[str, str] = {
            str(agent): str(token) for agent, token in (agent_tokens or {}).items()
            if token
        }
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
        try:
            rotate_log_if_needed(self.audit)
            with self.audit.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def scope_for_token(self, supplied: str | None) -> dict[str, Any] | None:
        """Resolve a bearer credential into {level, agent, agents}.

        level: 'full' (all operations), 'readonly' (all allowed agents, read
        only), 'agent' (read-only, scoped to one agent). None = unauthorized.
        """
        if not supplied:
            return None

        def _same(given: str, expected: str | None) -> bool:
            return bool(expected) and hmac.compare_digest(
                given.encode("utf-8"), expected.encode("utf-8"))

        if _same(supplied, self.token):
            return {"level": "full", "agent": None, "agents": None}
        if _same(supplied, self.read_only_token):
            return {"level": "readonly", "agent": None, "agents": None}
        for agent, token in self.agent_tokens.items():
            if _same(supplied, token):
                return {"level": "agent", "agent": agent, "agents": frozenset({agent})}
        return None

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
        agent = str(req.get("agent") or "dsh")
        if agent not in AGENT_IDS:
            return f"unknown agent: {agent}"
        if agent == "dsh":
            if target["kind"] in {"session", "any"} and target.get("sessionId") and not SESSION_ID_RE.fullmatch(str(target["sessionId"])):
                return "invalid sessionId"
        else:
            if target["kind"] in {"session", "any"} and target.get("sessionId") and not id_matches(agent, str(target["sessionId"])):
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
                       action: dict[str, Any], redact: bool = False) -> tuple[str, dict[str, Any]]:
        """Read-only window into a durable session log (see read_driver.py).

        The audit line records ids/counts only -- never event text.
        """
        session_id = str(req["target"].get("sessionId")
                         or (rows[0]["sessionId"] if rows else ""))
        if not session_id:
            return "failed", {"error": "bad_request", "message": "read needs a sessionId or a unique resolve"}
        include_trash = bool(action.get("includeTrash"))
        warnings: list[str] = []
        offset_value = action.get("offset")
        cursor_token = action.get("cursor")
        if cursor_token:
            cursor = _decode_cursor(cursor_token)
            if cursor is None:
                warnings.append("invalid_cursor")
            else:
                found = find_log(self.dsh_home, session_id, include_trash=include_trash)
                pre_snapshot = None
                if found is not None:
                    try:
                        stat = found[0].stat()
                        pre_snapshot = _snapshot_id("dsh", str(found[0]), stat.st_size,
                                                    stat.st_mtime_ns)
                    except OSError:
                        pre_snapshot = None
                if pre_snapshot is None or pre_snapshot != cursor["snapshot"]:
                    warnings.append("cursor_stale")
                else:
                    offset_value = cursor["offset"]
        try:
            result = read_session_log(
                self.dsh_home,
                session_id,
                scope=action.get("scope", "messages"),
                types=action.get("types"),
                limit=action.get("limit"),
                offset=offset_value,
                max_bytes=action.get("maxBytes"),
                include_reasoning=bool(action.get("includeReasoning")),
                include_trash=include_trash,
                cache_dir=self.root / "dsh-frame-cache",
            )
        except ReadError as error:
            return "failed", {"error": error.code, "message": error.message}
        snapshot_id = _snapshot_id("dsh", result.get("log"), result.get("compressedBytes"),
                                   result.get("decompressedBytes"))
        try:
            stat = Path(str(result.get("log"))).stat()
            snapshot_id = _snapshot_id("dsh", str(result.get("log")), stat.st_size,
                                       stat.st_mtime_ns)
        except OSError:
            pass
        result["snapshotId"] = snapshot_id
        result["cacheVersion"] = None
        result["nextCursor"] = (
            _encode_cursor(snapshot_id,
                           int(result.get("offset", 0)) + int(result.get("returned", 0)),
                           "head")
            if result.get("hasMore") else None
        )
        result["warnings"] = warnings
        if redact:
            redacted_events, redacted_count = redact_events(result.get("events") or [])
            result["events"] = redacted_events
            result["redacted"] = redacted_count
        self._audit("read", requestId=req["id"], sessionId=session_id,
                    scope=result["scope"], location=result["location"],
                    returned=result["returned"], matchedEvents=result["matchedEvents"])
        return "done", result

    def _read_cross_agent(self, req: dict[str, Any], action: dict[str, Any],
                          agent: str, scope: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
        """Bounded read for non-DSH agents via the session index.

        Fidelity is per-session: a turn-summary agent returns normalised
        summary events (200, with warnings) and never pretends it has raw
        messages; metadata-only sessions expose only the metadata scope.
        """
        if self.index is None:
            return "failed", {"error": "index_disabled",
                              "message": "cross-agent read needs a session index"}
        if agent not in self.allowed_agents:
            return "failed", {"error": "agent_not_allowed", "agent": agent}
        scope_agents = (scope or {}).get("agents")
        if scope_agents is not None and agent not in scope_agents:
            return "failed", {"error": "agent_not_allowed", "agent": agent}
        redact = bool(action.get("redact")) or bool(scope and scope.get("level") != "full")

        raw_id = str(req["target"].get("sessionId") or "")
        if not raw_id:
            return "failed", {"error": "bad_request", "message": "read needs a sessionId"}
        if not id_matches(agent, raw_id):
            return "failed", {"error": "invalid_sessionId", "agent": agent}
        record = self.index.get(agent, raw_id)
        if record is None and self.db is not None:
            # A session created after the last ingest is not in the index yet;
            # refresh this one agent on access so a direct id read can find it
            # and the meta.json is updated on the same access.
            self.db.refresh_agent(agent)
            record = self.index.get(agent, raw_id)
        if record is None:
            return "failed", {"error": "not_found", "agent": agent, "sessionId": raw_id}
        if record.state == "deleted":
            return "failed", {"error": "deleted", "agent": agent}

        scope = str(action.get("scope", "summary" if record.fidelity == "turn-summary" else "messages"))
        supported = list(record.supported_scopes)
        if scope not in supported:
            return "failed", {"error": "unsupported_scope", "scope": scope,
                              "supportedScopes": supported,
                              "message": "agent/session cannot provide this scope"}

        # maxScanBytes caps how much source text we are willing to parse.
        try:
            max_scan = int(action.get("maxScanBytes", 8 * 1024 * 1024))
        except (TypeError, ValueError):
            max_scan = 8 * 1024 * 1024
        max_scan = max(0, min(max_scan, 64 * 1024 * 1024))
        try:
            limit = int(action.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 500))
        try:
            offset = int(action.get("offset", 0))
        except (TypeError, ValueError):
            offset = 0
        offset = max(0, min(offset, 10_000_000))

        warnings: list[str] = []
        order = str(action.get("order", "head")).lower()
        if order not in {"head", "tail"}:
            order = "head"
        cursor_token = action.get("cursor")
        cursor = _decode_cursor(cursor_token) if cursor_token else None
        if cursor_token and cursor is None:
            warnings.append("invalid_cursor")

        # Database first. A hit is pure: no source stat, no source read, no
        # write. A miss reads the source and immediately writes that session
        # back into the database ("access may update"). Tail reads bypass the
        # cache: a cached body is a head-scanned prefix, so its "tail" is the
        # tail of that prefix rather than the tail of the live session.
        tail_mode = order == "tail"
        cached = (None if tail_mode or not self.db
                  else self.db.read_cached(agent, record.canonical_id))
        database_updated = False
        if cached is not None:
            events = list(cached["events"])
            scanned = int(cached.get("scannedBytes", 0) or 0)
            partial_last_line = bool(cached.get("partialLastLine", False))
            truncated_by = cached.get("truncatedBy")
            source = "local-database"
            cached_at = cached.get("cachedAt")
            if max_scan < scanned:
                # Honor the caller's scan bound on a cache hit too: never
                # return more body than a source read with the same budget.
                capped: list[dict[str, Any]] = []
                used = 0
                for event in events:
                    if used >= max_scan:
                        truncated_by = truncated_by or "scanCap"
                        break
                    capped.append(event)
                    used += len(json.dumps(event, ensure_ascii=False).encode("utf-8"))
                events = capped
        elif tail_mode:
            events, scanned, partial_last_line, truncated_by = collect_tail_events(
                record, max_scan)
            source = "agent-ndjson-tail"
            cached_at = None
        else:
            events, scanned, partial_last_line, truncated_by = collect_events(record, max_scan)
            source = "agent-ndjson"
            cached_at = None
            if self.db is not None:
                database_updated = self.db.update_on_access(
                    agent, record, events, scanned=scanned,
                    partial=partial_last_line, truncated=truncated_by)

        if cached is not None and len(record.parts) > 1:
            # Bodies cached before the chronology fix keep the old part
            # concatenation order; re-sort so offset/tail stay time-ordered.
            events = _merge_parts_by_time(events)
        if partial_last_line:
            warnings.append("partial_last_line_ignored")
        if record.fidelity == "turn-summary":
            warnings.append("summary_only_no_raw_messages")

        if cached is not None:
            parts_fingerprint = cached.get("partsFingerprint")
        else:
            parts_fingerprint = [[part.size, part.mtime_ns, part.ctime_ns, part.location]
                                 for part in record.parts]
        snapshot_id = _snapshot_id(
            "cross", agent, record.canonical_id,
            json.dumps(parts_fingerprint or [], sort_keys=True, ensure_ascii=False))
        if cursor is not None:
            if cursor["snapshot"] != snapshot_id:
                warnings.append("cursor_stale")
            else:
                offset = cursor["offset"]
                order = cursor["order"]

        if order == "tail":
            start = max(0, len(events) - offset - limit)
            end = max(0, len(events) - offset)
            window = events[start:end]
        else:
            window = events[offset:offset + limit]
        if len(window) < len(events) - offset:
            truncated_by = truncated_by or "limit"

        redacted_count = 0
        if redact:
            window, redacted_count = redact_events(window)
            warnings.append("redacted")
        stale = self.db.staleness() if self.db is not None else None
        result: dict[str, Any] = {
            "agent": agent,
            "canonicalSessionId": record.canonical_id,
            "fidelity": record.fidelity,
            "bodyAvailable": record.body_available,
            "readableFields": list(record.readable_fields),
            "supportedScopes": supported,
            "source": source,
            "databaseHit": cached is not None,
            "cachedAt": cached_at,
            "databaseUpdated": database_updated,
            "location": record.primary_location,
            "parts": [p.location for p in record.parts],
            "scope": scope,
            "order": order,
            "offset": offset,
            "returned": len(window),
            "totalMatched": len(events),
            "scannedBytes": scanned,
            "hasMore": truncated_by is not None,
            "truncatedBy": truncated_by,
            "snapshotId": snapshot_id,
            "cacheVersion": cached_at,
            "nextCursor": (
                _encode_cursor(snapshot_id, offset + len(window), order)
                if truncated_by is not None else None
            ),
            "partialLastLine": partial_last_line,
            "warnings": warnings,
            "redacted": redacted_count,
            "databaseStale": bool(stale and stale.get("stale")),
            "staleHint": (stale or {}).get("staleHint"),
            "events": window,
        }
        if scope == "metadata":
            result["metadata"] = record.to_dict()
        self._audit("read", requestId=req["id"], sessionId=record.canonical_id,
                    agent=agent, scope=scope, returned=len(window),
                    matchedEvents=len(events), fidelity=record.fidelity,
                    source=source, databaseHit=cached is not None)
        return "done", result

    @staticmethod
    def _normalise_agent_event(agent: str, row: dict[str, Any],
                               record: Any) -> dict[str, Any]:
        """Kept as a thin wrapper so existing callers/tests keep their shape."""
        return normalise_event(agent, row, getattr(record, "fidelity", "full"))

    def process(self, req: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        action = req["action"]
        action_type = action["type"]
        agent = str(req.get("agent") or "dsh")
        auth = req.get("auth") if isinstance(req.get("auth"), dict) else {}
        scope = self.scope_for_token(str(auth.get("token") or ""))
        scoped_agent = (scope or {}).get("agent")
        if scoped_agent is not None and agent != scoped_agent:
            return "failed", {"error": "agent_not_allowed", "agent": agent,
                              "message": "this token is scoped to another agent"}
        read_redact = (bool(action.get("redact"))
                       or bool(scope and scope.get("level") != "full"))

        # Cross-agent read never goes through _session_rows (DSH-only index).
        if agent != "dsh" and action_type == "read":
            return self._read_cross_agent(req, action, agent, scope=scope)
        # Cross-agent query/resolve also bypasses the DSH-only index.
        if agent != "dsh" and action_type == "query":
            if self.index is None:
                return "failed", {"error": "index_disabled"}
            if agent not in self.allowed_agents:
                return "failed", {"error": "agent_not_allowed", "agent": agent}
            q = action.get("query", {})
            text = str(q.get("text", "")) if isinstance(q, dict) else str(q)
            rows = [r.to_dict() for r in self.index.query(
                agent=agent, query=text, limit=int(q.get("limit", 50)) if isinstance(q, dict) else 50)]
            return "done", {"candidates": rows, "count": len(rows), "agent": agent}

        rows, error = self._session_rows(req)
        # Trashed sessions are outside sessions(); let the read driver find them.
        if action_type == "read" and error == "not_found" and action.get("includeTrash"):
            error = None
        if error:
            return "failed", {"error": error, "candidates": rows[:10] if error == "ambiguous_target" else None}

        if action_type == "read":
            return self._read_session(req, rows, action, redact=read_redact)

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
        return self._auth_level() is not None

    def _scope(self) -> dict[str, Any] | None:
        header = self.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else header
        supplied = supplied or self.headers.get("X-Function-Token", "")
        return self.bridge.scope_for_token(supplied)

    def _query_hmac(self, query: str) -> str:
        """Keyed digest for audit logs; raw queries are never persisted."""
        key = str(self.bridge.token or "function-bridge").encode("utf-8")
        return hmac.new(key, query.encode("utf-8"), hashlib.sha256).hexdigest()[:16]

    def _recall_session_events(self, agent: str, raw_id: str
                               ) -> tuple[list[dict[str, Any]] | None, str | None,
                                          dict[str, Any] | None]:
        """Read-only tail source for recall (never writes cache/meta)."""
        if agent == "dsh":
            try:
                # One tail snapshot (single frame-index load/build) instead of
                # a summary read followed by an offset read: during an active
                # turn the growing log invalidated the index twice and two
                # concurrent tail recalls could exceed the plugin timeout.
                result = read_session_log(
                    self.bridge.dsh_home, raw_id, scope="messages", limit=200,
                    tail=True, cache_dir=self.bridge.root / "dsh-frame-cache")
            except ReadError as error:
                return None, None, {"error": error.code, "message": error.message}
            return result.get("events") or [], canonical_id("dsh", raw_id), None
        if self.bridge.index is None:
            return None, None, {"error": "index_disabled",
                                "message": "recall needs a session index"}
        record = self.bridge.index.get(agent, raw_id)
        if record is None or record.state == "deleted":
            return None, None, {"error": "not_found", "agent": agent, "sessionId": raw_id}
        cached = (self.bridge.db.read_cached(agent, record.canonical_id)
                  if self.bridge.db is not None else None)
        if cached is not None:
            return list(cached.get("events") or []), record.canonical_id, None
        events, _, _, _ = collect_events(record)
        return events, record.canonical_id, None

    def _auth_level(self) -> str | None:
        """Return 'full', 'readonly', 'agent:<name>', or None."""
        scope = self._scope()
        if scope is None:
            return None
        if scope["level"] == "full":
            return "full"
        if scope["level"] == "readonly":
            return "readonly"
        return "agent:" + str(scope["agent"])

    def _scope_agents(self) -> set[str]:
        """Agents this credential may see: allowlist intersected with token scope."""
        scope = self._scope() or {}
        allowed = set(self.bridge.allowed_agents)
        if scope.get("agents") is not None:
            allowed &= set(scope["agents"])
        return allowed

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
            payload: dict[str, Any] = {
                "ok": True, "service": "function-bridge", "at": utc_now(),
                "pid": os.getpid(),
                "submitDriver": {"endpoints": len(self.bridge.submit_driver.endpoints())},
            }
            if self.bridge.db is not None:
                fresh = self.bridge.db.staleness()
                # Unauthenticated probe: only global state. Detailed counts,
                # ingest timestamps and index stats live in authenticated
                # /v2/database/status (scoped per token).
                payload["database"] = {"enabled": True, "stale": fresh["stale"]}
            else:
                payload["database"] = {"enabled": False}
            self._send(200, payload)
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if self.bridge.db is not None:
            # Only authenticated business traffic may re-arm the watcher;
            # /health probes and unauthenticated calls must not wake it.
            self.bridge.db.note_activity()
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
        if parsed.path == "/v2/database/status":
            if self.bridge.db is None:
                self._send(200, {"database": "disabled"})
                return
            payload = self.bridge.db.status()
            scope = self._scope() or {}
            if scope.get("agents") is not None:
                allowed = set(scope["agents"])
                payload["agents"] = {a: n for a, n in payload.get("agents", {}).items() if a in allowed}
                payload["agentsDetail"] = {a: d for a, d in payload.get("agentsDetail", {}).items() if a in allowed}
                payload["scope"] = sorted(allowed)
            self._send(200, payload)
            return
        if parsed.path == "/v2/sessions":
            bridge = self.bridge
            if bridge.index is None:
                self._send(200, {"sessions": [], "agents": [], "index": "disabled"})
                return
            params = parse_qs(parsed.query)
            agent = params.get("agent", [None])[0]
            workspace = params.get("workspace", [None])[0]
            query = params.get("query", [None])[0]
            try:
                limit = int(params.get("limit", [50])[0])
            except (TypeError, ValueError):
                limit = 50
            allowed_set = self._scope_agents()
            allowed = [a for a in AGENT_IDS if a in allowed_set]
            if agent:
                if agent not in AGENT_IDS:
                    self._send(400, {"error": "unknown_agent", "agent": agent})
                    return
                if agent not in allowed_set:
                    self._send(403, {"error": "agent_not_allowed", "agent": agent})
                    return
            rows = []
            for record in bridge.index.query(
                    agent=agent, workspace=workspace, query=query, limit=limit):
                row = record.to_dict()
                # /v2/recall accepts `sessionId`; list results must expose the
                # same spelling as an alias next to canonicalSessionId.
                row["sessionId"] = row.get("canonicalSessionId")
                rows.append(row)
            counts: dict[str, int] = {}
            for row in bridge.index.query(limit=10000):
                if row.agent in allowed_set:
                    counts[row.agent] = counts.get(row.agent, 0) + 1
            agents = [{"agent": a, "sessions": counts.get(a, 0),
                       "allowed": a in allowed_set} for a in AGENT_IDS]
            self._send(200, {"sessions": rows, "agents": agents,
                             "index": "enabled", "count": len(rows)})
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        if self.bridge.db is not None:
            self.bridge.db.note_activity()
        if parsed.path == "/v2/shutdown":
            if self._auth_level() != "full":
                self._send(403, {"error": "readonly_token",
                                 "message": "shutdown requires the full token"})
                return
            self._send(202, {"ok": True,
                             "message": "shutdown requested; bounded final ingest runs before exit"})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if parsed.path == "/v2/database/ingest":
            if self.bridge.db is None:
                self._send(400, {"error": "database_disabled"})
                return
            if self._auth_level() != "full":
                self._send(403, {"error": "readonly_token",
                                 "message": "manual ingest requires the full token"})
                return
            self._send(200, self.bridge.db.ingest(reason="manual"))
            return
        if parsed.path == "/v2/search":
            if self.bridge.db is None:
                self._send(400, {"error": "database_disabled"})
                return
            body = self._json_body() or {}
            query = str(body.get("query") or body.get("text") or "").strip()
            if not query:
                self._send(400, {"error": "bad_request", "message": "query is required"})
                return
            requested = body.get("agent") or body.get("agents")
            if requested is not None:
                if isinstance(requested, str):
                    requested = [requested]
                if not isinstance(requested, list) or not requested:
                    self._send(400, {"error": "bad_request",
                                     "message": "agent/agents must be a non-empty string or list"})
                    return
                unknown = [a for a in requested if a not in AGENT_IDS]
                if unknown:
                    self._send(400, {"error": "unknown_agent", "agent": unknown[0]})
                    return
            allowed_set = self._scope_agents()
            if requested is not None:
                bad = [a for a in requested if a not in allowed_set]
                if bad:
                    self._send(403, {"error": "agent_not_allowed", "agent": bad[0]})
                    return
                selected = set(requested) & allowed_set
                agents = [a for a in AGENT_IDS if a in selected]
            else:
                agents = [a for a in AGENT_IDS if a in allowed_set]
            try:
                limit = int(body.get("limit", 20))
            except (TypeError, ValueError):
                limit = 20
            scope = self._scope() or {}
            redact = (body.get("redact") is not False) or scope.get("level") != "full"
            result = self.bridge.db.search_bodies(query, agents=agents, limit=limit)
            if redact:
                for hit in result.get("results", []):
                    hit["snippets"] = [redact_text(s)[0] for s in hit.get("snippets", [])]
                result["redacted"] = True
            fresh = self.bridge.db.staleness()
            result["databaseStale"] = bool(fresh.get("stale"))
            result["staleHint"] = fresh.get("staleHint")
            self.bridge._audit("search", queryLength=len(query),
                               queryHmac=self._query_hmac(query), agents=agents,
                               returned=result.get("returned"), redacted=redact)
            self._send(200, result)
            return
        if parsed.path == "/v2/recall":
            if self.bridge.db is None:
                self._send(400, {"error": "database_disabled"})
                return
            body = self._json_body() or {}
            scope = self._scope() or {}
            scope_agent = scope.get("agent")
            allowed_set = self._scope_agents()
            requested = body.get("agents")
            if requested is not None:
                if isinstance(requested, str):
                    requested = [requested]
                if not isinstance(requested, list) or not requested:
                    self._send(400, {"error": "bad_request",
                                     "message": "agents must be a non-empty string or list"})
                    return
                unknown = [agent for agent in requested if agent not in AGENT_IDS]
                if unknown:
                    self._send(400, {"error": "unknown_agent", "agent": unknown[0]})
                    return
                bad = [agent for agent in requested if agent not in allowed_set]
                if bad:
                    self._send(403, {"error": "agent_not_allowed", "agent": bad[0]})
                    return
                selected = set(requested) & allowed_set
                agents = [agent for agent in AGENT_IDS if agent in selected]
            else:
                agents = [agent for agent in AGENT_IDS if agent in allowed_set]
            if not agents:
                self._send(403, {"error": "agent_not_allowed"})
                return

            def _int_arg(name: str, default: int, low: int, high: int) -> int:
                try:
                    value = int(body.get(name, default))
                except (TypeError, ValueError):
                    value = default
                return max(low, min(high, value))

            limit = _int_arg("limit", 5, 1, 20)
            max_snippet = _int_arg("maxSnippetChars", 400, 80, 2000)
            max_query = _int_arg("maxQueryChars", 1200, 100, 4000)
            max_events = _int_arg("maxEvents", 8, 1, 50)
            warnings: list[str] = []
            query_source = "text"
            events_used = 0
            exclude: tuple[str, str] | None = None
            query_text = ""
            # Explicit self-exclusion for text/messages callers. session-tail
            # always derives its own exclude below.
            raw_exclude = body.get("excludeSession")
            exclude_agent = str(body.get("excludeAgent") or body.get("agent") or scope_agent or "dsh")
            exclude_raw_id: str | None = None
            if isinstance(raw_exclude, dict):
                raw_sid = raw_exclude.get("sessionId") or raw_exclude.get("canonicalSessionId")
                if raw_sid:
                    exclude_raw_id = str(raw_sid)
                if raw_exclude.get("agent"):
                    exclude_agent = str(raw_exclude.get("agent"))
            elif isinstance(raw_exclude, (list, tuple)) and len(raw_exclude) == 2:
                exclude_agent = str(raw_exclude[0])
                exclude_raw_id = str(raw_exclude[1])
            elif isinstance(raw_exclude, str) and raw_exclude:
                exclude_raw_id = raw_exclude
            elif body.get("excludeSessionId"):
                exclude_raw_id = str(body.get("excludeSessionId"))
            if exclude_raw_id:
                if exclude_agent not in AGENT_IDS:
                    self._send(400, {"error": "unknown_agent", "agent": exclude_agent})
                    return
                if not id_matches(exclude_agent, exclude_raw_id):
                    self._send(400, {"error": "invalid_excludeSession",
                                     "agent": exclude_agent, "sessionId": exclude_raw_id})
                    return
                exclude = (exclude_agent, exclude_raw_id)
            raw_text = body.get("text")
            if isinstance(raw_text, str) and raw_text.strip():
                cleaned = clean_recall_text(raw_text)
                if len(cleaned) > max_query:
                    warnings.append("query_truncated")
                    cleaned = clip_query_text(cleaned, max_query)
                query_text = cleaned
                query_source = "text"
            elif body.get("messages") is not None:
                messages = body.get("messages")
                if not isinstance(messages, list):
                    self._send(400, {"error": "bad_request",
                                     "message": "messages must be a list"})
                    return
                built = build_recall_query(messages, max_events=max_events,
                                           max_chars=max_query)
                if built.get("truncated"):
                    warnings.append("query_truncated")
                query_text = built["query"]
                events_used = built["eventsUsed"]
                query_source = "messages"
            elif isinstance(raw_text, str):
                # Empty/whitespace text is a valid empty-query input
                # (200 + warnings=['empty_query']), not a malformed request.
                query_source = "text"
                query_text = ""
            elif body.get("sessionId"):
                raw_id = str(body.get("sessionId"))
                current_agent = str(body.get("agent") or scope_agent or "dsh")
                if current_agent not in AGENT_IDS:
                    self._send(400, {"error": "unknown_agent", "agent": current_agent})
                    return
                if current_agent not in allowed_set:
                    self._send(403, {"error": "agent_not_allowed", "agent": current_agent})
                    return
                if not id_matches(current_agent, raw_id):
                    other_agent = None
                    idx = getattr(self.bridge, "index", None)
                    for candidate_agent in AGENT_IDS:
                        if candidate_agent == current_agent or not id_matches(candidate_agent, raw_id):
                            continue
                        try:
                            found = idx.get(candidate_agent, raw_id) if idx is not None else None
                        except Exception:
                            found = None
                        if found is not None:
                            other_agent = candidate_agent
                            break
                        if other_agent is None:
                            other_agent = candidate_agent
                    payload: dict[str, Any] = {
                        "error": "invalid_sessionId", "agent": current_agent,
                        "sessionId": raw_id,
                        "reason": "wrong_agent" if other_agent else "malformed",
                        "message": (f"sessionId belongs to agent {other_agent}" if other_agent
                                    else "sessionId does not match this agent's ID format"),
                    }
                    if other_agent:
                        payload["actualAgent"] = other_agent
                    self._send(400, payload)
                    return
                events, canonical, error = self._recall_session_events(current_agent, raw_id)
                if error is not None:
                    err = error.get("error")
                    if err in {"not_found", "no_session_log"}:
                        self._send(404, {"error": "session_not_found",
                                         "agent": current_agent, "sessionId": raw_id,
                                         "message": error.get("message") or "session not found"})
                    else:
                        self._send(400, error)
                    return
                exclude = (current_agent, str(canonical))
                built = build_recall_query(events or [], max_events=max_events,
                                           max_chars=max_query)
                if built.get("truncated"):
                    warnings.append("query_truncated")
                query_text = built["query"]
                events_used = built["eventsUsed"]
                query_source = "session-tail"
            else:
                self._send(400, {"error": "bad_request",
                                 "message": "recall needs sessionId, messages or text"})
                return
            # Recall content is private by default: explicit redact=false is
            # the only way to disable redaction for a full-scope token.
            redact = (body.get("redact") is not False) or scope.get("level") != "full"
            pool = _get_recall_pool(
                str(self.bridge.db.root), str(self.bridge.root), str(self.bridge.dsh_home))
            if pool is not None:
                try:
                    result = pool.apply(_recall_worker, (
                        str(self.bridge.db.root), str(self.bridge.root), str(self.bridge.dsh_home),
                        query_text, [str(a) for a in agents],
                        [str(x) for x in exclude] if exclude else None,
                        limit, max_snippet, redact, query_source, events_used, warnings))
                except Exception:
                    result = recall(
                        self.bridge.db, query_text, agents=agents, exclude=exclude,
                        limit=limit, max_snippet_chars=max_snippet, redact=redact,
                        query_source=query_source, events_used=events_used, warnings=warnings)
            else:
                result = recall(
                    self.bridge.db, query_text, agents=agents, exclude=exclude,
                    limit=limit, max_snippet_chars=max_snippet, redact=redact,
                    query_source=query_source, events_used=events_used, warnings=warnings)
            fresh = self.bridge.db.staleness()
            result["databaseStale"] = bool(fresh.get("stale"))
            result["staleHint"] = fresh.get("staleHint")
            self.bridge._audit("recall", queryLength=len(query_text),
                               queryHmac=self._query_hmac(query_text), agents=agents,
                               querySource=query_source,
                               returned=result.get("returned"), redacted=redact)
            self._send(200, result)
            return
        if parsed.path == "/resolve":
            body = self._json_body() or {}
            try:
                limit = int(body.get("limit", DEFAULT_LIMIT))
            except (TypeError, ValueError):
                limit = DEFAULT_LIMIT
            agent = str(body.get("agent") or "dsh")
            scope_agent = (self._scope() or {}).get("agent")
            if scope_agent is not None and agent != scope_agent:
                self._send(403, {"error": "agent_not_allowed", "agent": agent})
                return
            if agent != "dsh":
                if agent not in AGENT_IDS:
                    self._send(400, {"error": "unknown_agent", "agent": agent})
                    return
                if self.bridge.index is None:
                    self._send(200, {"query": str(body.get("query", "")), "candidates": [],
                                     "count": 0, "ambiguous": False, "agent": agent,
                                     "index": "disabled"})
                    return
                if agent not in self._scope_agents():
                    self._send(403, {"error": "agent_not_allowed", "agent": agent})
                    return
                rows = [r.to_dict() for r in self.bridge.index.query(
                    agent=agent, query=str(body.get("query", "")), limit=limit)]
                self._send(200, {"query": str(body.get("query", "")), "candidates": rows,
                                 "count": len(rows), "ambiguous": False, "agent": agent,
                                 "reason": "index_metadata"})
                return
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
            if self._auth_level() != "full":
                action_type = str((body or {}).get("action", {}).get("type", ""))
                if action_type not in {"read", "query", "status"}:
                    self._send(403, {"error": "readonly_token", "action": action_type,
                                     "message": "read-only token cannot mutate sessions"})
                    return
                scope_agent = (self._scope() or {}).get("agent")
                if scope_agent is not None and str((body or {}).get("agent") or "dsh") != scope_agent:
                    self._send(403, {"error": "agent_not_allowed",
                                     "agent": str((body or {}).get("agent") or "dsh")})
                    return
            code, ack = self.bridge.accept(body)
            self._send(code, ack)
            return
        self._send(404, {"error": "not_found"})


_INFLIGHT_LOCK = threading.Lock()


def _install_inflight_counter() -> None:
    """Count in-flight business requests (``/health`` and ``/v2/shutdown`` excluded)."""
    if getattr(Handler, "_inflight_installed", False):
        return
    Handler.inflight = 0  # type: ignore[attr-defined]
    Handler._inflight_installed = True  # type: ignore[attr-defined]
    for name in ("do_GET", "do_POST"):
        original = getattr(Handler, name)

        def wrapper(self: Any, _original: Any = original) -> Any:
            path = (self.path or "").split("?", 1)[0]
            if path in ("/health", "/v2/shutdown"):
                return _original(self)
            with _INFLIGHT_LOCK:
                Handler.inflight += 1
            try:
                return _original(self)
            finally:
                with _INFLIGHT_LOCK:
                    Handler.inflight -= 1

        setattr(Handler, name, wrapper)


def _auto_exit_decision(now: float, started: float, no_agents_since: float | None,
                        last_activity: float, inflight: int, writer_busy: bool, *,
                        exit_when_no_agents: bool, no_agent_grace: float,
                        idle_exit_after: float, min_uptime: float) -> str | None:
    """Pure process-level exit decision; returns the reason or ``None``."""
    if now - started < min_uptime:
        return None
    if inflight > 0 or writer_busy:
        return None
    quiet = last_activity <= 0 or (now - last_activity) >= 30.0
    if exit_when_no_agents and no_agents_since is not None:
        window = 15.0 + max(0.0, no_agent_grace)
        if (now - no_agents_since) >= window and quiet:
            return "no-agent-exit"
    if idle_exit_after > 0:
        reference = max(started, last_activity if last_activity > 0 else 0.0)
        if (now - reference) >= idle_exit_after:
            return "idle-exit"
    return None


def _start_auto_exit(server: ThreadingHTTPServer, db: LocalDatabase | None,
                     args: Any, reason_box: dict[str, str]) -> threading.Thread | None:
    """Daemon thread that only calls ``server.shutdown()`` (same path as /v2/shutdown)."""
    if not args.exit_when_no_agents and args.idle_exit_after <= 0:
        return None
    started = time.time()

    def loop() -> None:
        no_agents_since: float | None = None
        while True:
            time.sleep(1.0)
            now = time.time()
            if args.exit_when_no_agents:
                snapshot = agent_pids(process_snapshot())
                if any(pids for pids in snapshot.values()):
                    no_agents_since = None
                elif no_agents_since is None:
                    no_agents_since = now
            with _INFLIGHT_LOCK:
                inflight = int(getattr(Handler, "inflight", 0))
            last_activity = float(getattr(db, "last_activity", 0.0) or 0.0) if db is not None else 0.0
            writer_busy = bool(getattr(db, "_writer_busy", False))
            reason = _auto_exit_decision(
                now, started, no_agents_since, last_activity, inflight, writer_busy,
                exit_when_no_agents=args.exit_when_no_agents,
                no_agent_grace=args.no_agent_grace,
                idle_exit_after=args.idle_exit_after,
                min_uptime=args.auto_exit_min_uptime,
            )
            if reason is None:
                continue
            reason_box["reason"] = reason
            if db is not None:
                try:
                    db._log({"at": utc_now(), "reason": "auto_exit", "why": reason,
                             "inflight": inflight})
                except BaseException:
                    pass
            server.shutdown()
            return

    thread = threading.Thread(target=loop, name="auto-exit", daemon=True)
    thread.start()
    return thread


def _bounded_exit(db: LocalDatabase | None, watcher: AgentLaunchWatcher | None,
                  server: ThreadingHTTPServer, timeout: float,
                  reason: str = "bridge-exit") -> None:
    """Best-effort shutdown: stop watcher, bounded final ingest, close server.

    The total budget is ``timeout`` seconds (0 disables the final ingest).
    A second signal (KeyboardInterrupt during cleanup) aborts the ingest and
    is recorded as ``bridge_exit_ingest_failed``; the server still closes.
    """
    deadline = time.time() + timeout if timeout > 0 else None
    ingested = False
    try:
        if watcher is not None:
            watcher.stop()
        if db is not None and deadline is not None:
            remaining = max(0.0, deadline - time.time())
            if remaining > 0:
                try:
                    db.ingest(reason=reason, force_body=False,
                              lock_timeout=min(2.0, remaining),
                              deadline=deadline,
                              busy_wait=min(1.0, remaining))
                    ingested = True
                except BaseException as error:  # includes a second Ctrl+C
                    db._log({"at": utc_now(), "reason": "bridge_exit_ingest_failed",
                             "error": f"{type(error).__name__}: {error}"})
        if db is not None:
            db.note_process_exit(reason, skipped=not ingested)
    finally:
        _close_recall_pool()
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--root", type=Path, default=Path.home() / ".function-bridge")
    parser.add_argument("--dsh-home", type=Path, default=Path(os.environ.get("DSH_HOME", Path.home() / ".dsh")))
    parser.add_argument("--allow-agents", nargs="*", default=None, metavar="AGENT",
                        help="enable cross-agent index for these agents (default: DSH only)")
    parser.add_argument("--database", type=Path,
                        default=Path(os.environ.get("FUNCTION_BRIDGE_DATABASE",
                                                    default_database_root())),
                        help="folder database root (default: <bridge>/database)")
    parser.add_argument("--ingest-min-interval", type=float, default=DEFAULT_MIN_INTERVAL,
                        help="debounce seconds between launch-triggered ingests")
    parser.add_argument("--ingest-tick", type=float, default=DEFAULT_TICK,
                        help="agent-launch watcher poll interval")
    parser.add_argument("--launch-rearm-grace", type=float, default=DEFAULT_REARM_GRACE,
                        help="seconds to keep watching after a lazy re-arm (default 30)")
    parser.add_argument("--cache-max-events", type=int, default=DEFAULT_CACHE_MAX_EVENTS,
                        help="never cache a body with more events than this")
    parser.add_argument("--dsh-cache-max-events", type=int, default=DEFAULT_DSH_CACHE_MAX_EVENTS,
                        help="max text events cached per DSH session for search (default 8000)")
    parser.add_argument("--stale-after-hours", type=float, default=DEFAULT_STALE_AFTER / 3600.0,
                        help="warn when the database is older than this (default 6h)")
    parser.add_argument("--log-max-mb", type=float, default=DEFAULT_LOG_MAX_BYTES / (1024 * 1024),
                        help="rotate append-only logs at this size (default 5 MB)")
    parser.add_argument("--no-launch-watch", action="store_true",
                        help="disable the agent-launch watcher (manual ingest only)")
    parser.add_argument("--trae-cloud-import", action="store_true",
                        help="sync Trae CN cloud sessions into <database>/trae/cloud before ingest")
    parser.add_argument("--workbuddy-cloud-import", action="store_true",
                        help="sync WorkBuddy cloud conversations into <database>/workbuddy/cloud before ingest")
    parser.add_argument("--ingest-now", action="store_true",
                        help="run one bulk ingest and exit (no HTTP server, no token needed)")
    parser.add_argument("--exit-ingest-timeout", type=float, default=5.0,
                        help="total seconds for the bounded final ingest on SIGINT/SIGTERM (0 disables)")
    parser.add_argument("--exit-when-no-agents", action="store_true",
                        help="exit once no agent process has been seen for a while (default: off)")
    parser.add_argument("--no-agent-grace", type=float, default=20.0,
                        help="extra seconds after the 15s no-agent window (default 20)")
    parser.add_argument("--auto-exit-min-uptime", type=float, default=60.0,
                        help="minimum process uptime before any auto-exit (default 60)")
    parser.add_argument("--idle-exit-after", type=float, default=0.0,
                        help="exit after this many idle seconds without business requests (0 = off)")
    args = parser.parse_args()

    token = os.environ.get("FUNCTION_BRIDGE_TOKEN")
    if not args.ingest_now and not token:
        print("FUNCTION_BRIDGE_TOKEN is required", file=os.sys.stderr)
        return 2

    # Cross-agent layer is opt-in via --allow-agents (default: DSH only, no
    # index). This keeps every v1 behaviour byte-for-byte identical unless the
    # operator explicitly enables more agents.
    enable_index = bool(args.allow_agents) or args.ingest_now
    session_index = SessionIndex(args.root, args.dsh_home) if enable_index else None
    db: LocalDatabase | None = None
    watcher: AgentLaunchWatcher | None = None
    if session_index is not None:
        db = LocalDatabase(args.database, session_index,
                           cache_max_events=args.cache_max_events,
                           dsh_cache_max_events=args.dsh_cache_max_events,
                           stale_after=max(0.0, args.stale_after_hours) * 3600.0,
                           log_max_bytes=int(max(0.0, args.log_max_mb) * 1024 * 1024))
        db.ensure_layout()
        trae_cloud_dir = db.root / "trae" / "cloud"
        session_index.trae_cloud_dir = trae_cloud_dir
        workbuddy_cloud_dir = db.root / "workbuddy" / "cloud"
        session_index.workbuddy_cloud_dir = workbuddy_cloud_dir
        cloud_flags = {
            "trae": args.trae_cloud_import or os.environ.get(
                "FUNCTION_BRIDGE_TRAE_CLOUD", "").strip().lower() in {"1", "true", "yes"},
            "workbuddy": args.workbuddy_cloud_import or os.environ.get(
                "FUNCTION_BRIDGE_WORKBUDDY_CLOUD", "").strip().lower() in {"1", "true", "yes"},
        }
        enabled_clouds = [name for name, enabled in cloud_flags.items() if enabled]
        if len(enabled_clouds) == 1:
            only = enabled_clouds[0]
            if only == "trae":
                db.cloud_sync = lambda: sync_trae_cloud(trae_cloud_dir)
            else:
                db.cloud_sync = lambda: sync_workbuddy_cloud(workbuddy_cloud_dir)
        elif len(enabled_clouds) > 1:
            def _sync_all_clouds() -> dict[str, Any]:
                result: dict[str, Any] = {}
                syncs = {"trae": lambda: sync_trae_cloud(trae_cloud_dir),
                         "workbuddy": lambda: sync_workbuddy_cloud(workbuddy_cloud_dir)}
                for name in enabled_clouds:
                    try:
                        result[name] = syncs[name]()
                    except Exception as error:
                        result[name] = {"error": f"{type(error).__name__}: {error}"}
                return result
            db.cloud_sync = _sync_all_clouds
        if not db.load_into_index() and session_index.path.is_file():
            # Lossless migration from the old single-file snapshot.
            session_index.load()
            db.request_ingest()
        if args.ingest_now:
            stats = db.ingest(reason="manual")
            print(f"database: {db.root}")
            print(f"ingest: {json.dumps(stats, ensure_ascii=False)}")
            return 0
        user_home = (args.dsh_home.parent if args.dsh_home.name == ".dsh"
                     else args.dsh_home)
        if not args.no_launch_watch:
            watcher = AgentLaunchWatcher(
                db, user_home, min_interval=args.ingest_min_interval,
                tick=args.ingest_tick, rearm_grace=args.launch_rearm_grace)
        print(f"local database: {db.root} (trigger: on-agent-launch, "
              f"access may update)")

    agent_tokens: dict[str, str] = {}
    raw_tokens = os.environ.get("FUNCTION_BRIDGE_AGENT_TOKENS", "")
    for item in raw_tokens.split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, value = item.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not value or name not in AGENT_IDS:
            print(f"ignoring invalid FUNCTION_BRIDGE_AGENT_TOKENS entry: {item[:40]}",
                  file=os.sys.stderr)
            continue
        agent_tokens[name] = value

    bridge = Bridge(
        args.root, args.dsh_home, token,
        session_index=session_index,
        allowed_agents=args.allow_agents,
        read_only_token=os.environ.get("FUNCTION_BRIDGE_READONLY_TOKEN"),
        local_db=db,
        agent_tokens=agent_tokens or None,
    )
    Handler.bridge = bridge
    _install_inflight_counter()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    if watcher is not None:
        watcher.start()
        # The watcher stops itself when every agent has exited; any subsequent
        # HTTP activity re-arms it so a later agent launch is still detected.
        db._on_activity = watcher.ensure_running
    reason_box = {"reason": "bridge-exit"}
    if _start_auto_exit(server, db, args, reason_box) is not None:
        print(f"auto-exit enabled: no-agents={args.exit_when_no_agents} "
              f"grace={args.no_agent_grace}s idle={args.idle_exit_after}s "
              f"min-uptime={args.auto_exit_min_uptime}s")
    print(f"function-bridge listening on http://{args.host}:{args.port}")
    # Spawn/import the recall workers before the first request needs them; the
    # HTTP server starts immediately and a request that arrives during warmup
    # simply queues behind the short warm task.
    _start_recall_pool_warmup(
        str(db.root) if db is not None else None,
        str(args.root), str(args.dsh_home))

    def _handle_term(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_term)
            except (ValueError, OSError):
                pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            _bounded_exit(db, watcher, server, max(0.0, float(args.exit_ingest_timeout)),
                          reason=reason_box["reason"])
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
