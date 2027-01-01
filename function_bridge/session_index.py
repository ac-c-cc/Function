"""Cross-agent session index (P0, read-only).

Design notes (2026-12-17, peer review by the 'plugin' DSH session):

- One declarative profile covers the NDJSON families (WorkBuddy / CodeBuddy /
  TRAE); DSH keeps a bespoke adapter because of zstd multi-frame + projection
  titles. No adapter parses a format that the index then parses again: adapters
  expose ``enumerate()`` and the index only consumes / persists / invalidates.
- Identity is ``(agent, canonicalId)`` with aliases; a title is never a key.
- ``fidelity`` is per-session (not per-agent): DSH itself has projection-only
  sessions, CodeBuddy has zero-byte files. ``readable`` booleans are too lossy.
- ``parts`` models "session != one file": TRAE has daily snapshots, WorkBuddy
  has subagent jsonl, DSH can have a log plus trash copies.
- Incremental refresh uses a 4-tuple (size, mtime_ns, ctime_ns, path) plus a
  prefix hash to survive touch-without-change. deleted sessions become
  tombstones; metadata-only sessions are ``unreadable``, not missing.

This module never writes to any agent's source storage.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

# ---- identity ---------------------------------------------------------------

ID_PATTERNS: dict[str, re.Pattern[str]] = {
    "dsh": re.compile(r"^(?:session-)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I),
    # Local sessions are UUIDs; WorkBuddy cloud conversations use numeric ids.
    "workbuddy": re.compile(r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9]{10,24})$", re.I),
    "codebuddy": re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I),
    "trae": re.compile(r"^[0-9a-f]{24}$", re.I),
    "orca": re.compile(r"^[0-9a-f\-]{8,64}$", re.I),
}
AGENT_IDS = tuple(ID_PATTERNS)


def canonical_id(agent: str, raw: str) -> str:
    """Normalize an agent-specific id into a stable canonical form."""
    value = str(raw).strip()
    if agent in {"dsh", "workbuddy", "codebuddy"}:
        return value.lower().removeprefix("session-")
    if agent == "trae":
        return value.lower()
    return value


def aliases(agent: str, canonical: str) -> list[str]:
    """All accepted spellings of a canonical id (never includes the title)."""
    out = [canonical]
    if agent == "dsh":
        out.append("session-" + canonical)
    return out


def id_matches(agent: str, raw: str) -> bool:
    pattern = ID_PATTERNS.get(agent)
    return bool(pattern and pattern.fullmatch(str(raw).removeprefix("session-")))


# ---- fidelity ---------------------------------------------------------------

FIDELITIES = ("full", "turn-summary", "metadata", "none")


def fidelity_rank(value: str) -> int:
    """Higher means more content can be returned."""
    return {"none": 0, "metadata": 1, "turn-summary": 2, "full": 3}.get(value, 0)


SUPPORTED_SCOPES: dict[str, tuple[str, ...]] = {
    "full": ("messages", "turns", "events", "summary", "metadata", "raw"),
    "turn-summary": ("summary", "metadata"),
    "metadata": ("metadata",),
    "none": (),
}


# ---- declarative NDJSON profile --------------------------------------------

@dataclass(frozen=True)
class JsonProfile:
    """A mapping from one agent's NDJSON family to normalised metadata.

    ``line_kind`` may point at a field holding a discriminator; when it does,
    only lines whose discriminator equals ``line_kind_value`` are used to seed
    metadata. This is what keeps WorkBuddy's ``file-history-snapshot`` lines
    (no sessionId/cwd) out of the index without hardcoding agent names.
    """

    agent: str
    glob: str
    id_field: str = "sessionId"
    ts_field: str = "timestamp"
    cwd_field: str = "cwd"
    role_field: str = "role"
    text_path: tuple[str, ...] = ("content",)
    line_kind: str | None = None
    line_kind_value: str | None = None
    dedupe_key: str = "messageId"
    fidelity: str = "full"
    summary_only: bool = False


# Profiles are data, not code paths: the same engine reads WB, CB and TRAE.
NDJSON_PROFILES: tuple[JsonProfile, ...] = (
    JsonProfile(
        agent="workbuddy",
        glob="projects/*/*.jsonl",
        role_field="role",
        summary_only=False,
    ),
    JsonProfile(
        agent="codebuddy",
        glob="projects/*/*.jsonl",
        role_field="role",
        summary_only=False,
    ),
    JsonProfile(
        agent="trae",
        glob="memory/projects/**/session_memory_*.jsonl",
        id_field="_sessionId",       # injected from the filename by the adapter
        ts_field="message_summary_time",
        cwd_field="_cwd",            # injected from the directory slug
        line_kind=None,
        dedupe_key="message_id",
        fidelity="turn-summary",
        summary_only=True,
    ),
)


# ---- records ----------------------------------------------------------------

@dataclass
class SessionPart:
    """One physical source file for a session (snapshots / subagents / trash)."""

    location: str
    role: str = "primary"            # primary | snapshot | subagent | trash
    size: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0
    prefix_hash: str = ""


@dataclass
class SessionRecord:
    agent: str
    canonical_id: str
    alias_ids: list[str] = field(default_factory=list)
    title: str | None = None
    workspace: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    message_count: int | None = None
    summarized_turns: int | None = None
    fidelity: str = "metadata"
    body_available: bool = False
    readable_fields: list[str] = field(default_factory=list)
    supported_scopes: list[str] = field(default_factory=list)
    state: str = "active"            # active | deleted | unreadable
    format_version: str | None = None
    degraded: bool = False
    primary_location: str = ""
    parts: list[SessionPart] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "canonicalSessionId": self.canonical_id,
            "aliases": self.alias_ids,
            "title": self.title,
            "workspace": self.workspace,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "messageCount": self.message_count,
            "summarizedTurns": self.summarized_turns,
            "fidelity": self.fidelity,
            "bodyAvailable": self.body_available,
            "readableFields": self.readable_fields,
            "supportedScopes": self.supported_scopes,
            "state": self.state,
            "formatVersion": self.format_version,
            "degraded": self.degraded,
            "primaryLocation": self.primary_location,
            "parts": [vars(p) for p in self.parts],
        }


def _utc(ts: Any) -> str | None:
    """Best-effort timestamp -> ISO Z string."""
    if isinstance(ts, (int, float)):
        try:
            value = ts / 1000 if ts > 1e11 else ts
            return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")
        except (OSError, ValueError, OverflowError):
            return None
    if isinstance(ts, str) and ts:
        return ts
    return None


def _first_line(path: Path, *, seed_fields: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """Parse a seed row from the head of an NDJSON file.

    WorkBuddy files do not always start with a metadata row: 6 of 14 local
    files begin with a ``message``/``meta`` row that has sessionId but no cwd.
    Scan a bounded number of lines and keep the richest dict, so schema drift
    degrades to "less metadata" rather than "no session". A trailing partial
    line is tolerated and reported by the caller via ``degraded``.
    """
    best: dict[str, Any] | None = None
    best_score = -1
    tried = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if tried >= 16:
                    break
                if not line.strip():
                    continue
                tried += 1
                try:
                    value = json.loads(line)
                except ValueError:
                    break  # partial last line / truncated head
                if not isinstance(value, dict):
                    continue
                score = sum(1 for key in seed_fields if value.get(key) is not None)
                if score > best_score:
                    best, best_score = value, score
                if best_score >= len(seed_fields):
                    break
    except OSError:
        return None
    return best


def _title_from_head(path: Path, limit: int = 32) -> str | None:
    """WorkBuddy/CodeBuddy store the display title in an ``ai-title`` row."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for i, line in enumerate(handle):
                if i >= limit:
                    break
                try:
                    row = json.loads(line)
                except ValueError:
                    break
                if not isinstance(row, dict):
                    continue
                if row.get("type") in {"ai-title", "session-title", "title"}:
                    for key in ("aiTitle", "title", "text", "name"):
                        value = row.get(key)
                        if isinstance(value, str) and value.strip():
                            return value.strip()[:200]
                    content = row.get("content")
                    if isinstance(content, list):
                        for part in content:
                            if isinstance(part, dict) and isinstance(part.get("text"), str):
                                return part["text"].strip()[:200]
    except OSError:
        return None
    return None


def _prefix_hash(path: Path, size: int) -> str:
    """Hash a small prefix so touch-without-change can be detected."""
    try:
        with path.open("rb") as handle:
            return hashlib.sha256(handle.read(min(size, 4096))).hexdigest()[:16]
    except OSError:
        return ""


def _part(path: Path, role: str) -> SessionPart:
    try:
        st = path.stat()
    except OSError:
        st = None
    return SessionPart(
        location=str(path),
        role=role,
        size=st.st_size if st else 0,
        mtime_ns=st.st_mtime_ns if st else 0,
        ctime_ns=st.st_ctime_ns if st else 0,
        prefix_hash=_prefix_hash(path, st.st_size) if st else "",
    )


def _fingerprint(part: SessionPart) -> tuple[int, int, int, str]:
    return (part.size, part.mtime_ns, part.ctime_ns, part.location)


# ---- NDJSON adapter ---------------------------------------------------------

def enumerate_json_profile(home: Path, profile: JsonProfile) -> list[SessionRecord]:
    """Enumerate one declarative profile into SessionRecords (read-only)."""
    root = home / ".trae-cn" if profile.agent == "trae" else home / (
        ".workbuddy" if profile.agent == "workbuddy" else ".codebuddy"
    )
    by_id: dict[str, SessionRecord] = {}

    for path in sorted(root.glob(profile.glob)):
        part = _part(path, "primary")
        # TRAE: session id lives in the filename; cwd is encoded in the directory.
        trae_id = re.match(r"session_memory_([0-9a-f]{24})\.jsonl$", path.name)
        seed = _first_line(path, seed_fields=(
            profile.id_field, profile.cwd_field, profile.ts_field,
        )) or {}
        raw_id = trae_id.group(1) if trae_id else seed.get(profile.id_field) or path.stem
        if profile.agent == "trae" and not trae_id:
            continue
        if not id_matches(profile.agent, str(raw_id)):
            continue
        cid = canonical_id(profile.agent, str(raw_id))
        rec = by_id.get(cid)
        if rec is None:
            fidelity = profile.fidelity
            body_available = part.size > 0 and not profile.summary_only
            if profile.summary_only:
                fidelity = "turn-summary"
            elif part.size == 0:
                fidelity = "metadata"
            rec = SessionRecord(
                agent=profile.agent,
                canonical_id=cid,
                alias_ids=aliases(profile.agent, cid),
                title=(seed.get("intent") if profile.agent == "trae"
                       else _title_from_head(path)),
                workspace=(path.parent.parent.name if profile.agent == "trae"
                           else seed.get(profile.cwd_field)),
                created_at=_utc(seed.get(profile.ts_field)),
                updated_at=_utc(seed.get(profile.ts_field)),
                fidelity=fidelity,
                body_available=body_available,
                readable_fields=(["title", "summary", "messageId", "time", "messageCount"]
                                 if profile.summary_only else ["title", "cwd", "messages"]),
                supported_scopes=list(SUPPORTED_SCOPES.get(fidelity, ())),
                state=("unreadable" if part.size == 0 else "active"),
                degraded=(not seed),
                primary_location=str(path),
                summarized_turns=(1 if profile.summary_only else None),
            )
            by_id[cid] = rec
        else:
            # TRAE daily snapshots: keep the newest as primary, count parts.
            rec.parts.append(part)
            newer = part.mtime_ns > _part(Path(rec.primary_location), "primary").mtime_ns
            if newer:
                rec.primary_location = str(path)
                rec.title = seed.get("intent") or rec.title
                rec.updated_at = _utc(seed.get(profile.ts_field)) or rec.updated_at
            rec.summarized_turns = (rec.summarized_turns or 0) + 1
            rec.message_count = None  # summary lines are NOT messages
            continue
        rec.parts = [part]

    # WorkBuddy subagents are parts of the parent session, never standalone.
    if profile.agent == "workbuddy":
        for sub in sorted(root.glob("projects/*/*/subagents/agent-*.jsonl")):
            parent_id = sub.parent.parent.name
            cid = canonical_id("workbuddy", parent_id)
            rec = by_id.get(cid)
            if rec is not None:
                rec.parts.append(_part(sub, "subagent"))

    for rec in by_id.values():
        rec.alias_ids = aliases(profile.agent, rec.canonical_id)
        rec.supported_scopes = list(SUPPORTED_SCOPES.get(rec.fidelity, ()))
    return list(by_id.values())


# ---- TRAE cloud snapshot adapter --------------------------------------------

def enumerate_trae_cloud(cloud_dir: Path) -> list[SessionRecord]:
    """Enumerate bridge-owned Trae cloud snapshots (written by trae_cloud.py).

    A cloud snapshot is a normal NDJSON part, so the index treats it like any
    other source file: the stat-based fingerprint invalidates the body cache
    when the snapshot is rewritten after a cloud update.
    """
    cloud_dir = Path(cloud_dir)
    index_path = cloud_dir / "index.json"
    if not index_path.is_file():
        return []
    try:
        doc = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    sessions = doc.get("sessions") if isinstance(doc, dict) else None
    if not isinstance(sessions, dict):
        return []
    out: list[SessionRecord] = []
    for sid, meta in sessions.items():
        if not isinstance(meta, dict) or not id_matches("trae", str(sid)):
            continue
        snapshot = cloud_dir / f"{sid}.jsonl"
        if not snapshot.is_file():
            continue
        part = _part(snapshot, "primary")
        cid = canonical_id("trae", str(sid))
        fidelity = "full" if part.size > 0 else "metadata"
        out.append(SessionRecord(
            agent="trae",
            canonical_id=cid,
            alias_ids=aliases("trae", cid),
            title=meta.get("title"),
            workspace=meta.get("workspace"),
            created_at=meta.get("createdAt"),
            updated_at=meta.get("updatedAt"),
            message_count=meta.get("messageCount"),
            fidelity=fidelity,
            body_available=part.size > 0,
            readable_fields=["title", "workspace", "messages"] if part.size > 0 else ["title"],
            supported_scopes=list(SUPPORTED_SCOPES.get(fidelity, ())),
            state="active" if part.size > 0 else "unreadable",
            degraded=False,
            primary_location=str(snapshot),
            parts=[part],
        ))
    return out


# ---- WORKBUDDY cloud snapshot adapter ---------------------------------------

def enumerate_workbuddy_cloud(cloud_dir: Path) -> list[SessionRecord]:
    """Enumerate bridge-owned WorkBuddy cloud snapshots (workbuddy_cloud.py)."""
    cloud_dir = Path(cloud_dir)
    index_path = cloud_dir / "index.json"
    if not index_path.is_file():
        return []
    try:
        doc = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    sessions = doc.get("sessions") if isinstance(doc, dict) else None
    if not isinstance(sessions, dict):
        return []
    out: list[SessionRecord] = []
    for sid, meta in sessions.items():
        if not isinstance(meta, dict) or not id_matches("workbuddy", str(sid)):
            continue
        snapshot = cloud_dir / f"{sid}.jsonl"
        if not snapshot.is_file():
            continue
        part = _part(snapshot, "primary")
        cid = canonical_id("workbuddy", str(sid))
        fidelity = "full" if part.size > 0 else "metadata"
        out.append(SessionRecord(
            agent="workbuddy",
            canonical_id=cid,
            alias_ids=aliases("workbuddy", cid),
            title=meta.get("title"),
            workspace=meta.get("workspace"),
            created_at=meta.get("createdAt"),
            updated_at=meta.get("updatedAt"),
            message_count=meta.get("messageCount"),
            fidelity=fidelity,
            body_available=part.size > 0,
            readable_fields=["title", "workspace", "messages"] if part.size > 0 else ["title"],
            supported_scopes=list(SUPPORTED_SCOPES.get(fidelity, ())),
            state="active" if part.size > 0 else "unreadable",
            degraded=False,
            primary_location=str(snapshot),
            parts=[part],
        ))
    return out


# ---- DSH adapter (bespoke: zstd + projection) -------------------------------

def _dsh_projection_is_blank(rows: dict[str, Any]) -> bool:
    """True for a never-started DSH draft projection.

    DSH persists a projection with ``sessionListMetadata.blank=true`` for
    empty "New Session" shells. They have no title, prompt, token usage or
    session log; counting them as unreadable sessions invents phantoms.
    """
    metadata = rows.get("sessionListMetadata")
    if isinstance(metadata, dict):
        val = metadata.get("val")
        if isinstance(val, dict) and val.get("blank") is True:
            return True
    return False


def enumerate_dsh(home: Path) -> list[SessionRecord]:
    """Enumerate DSH projections; never decompress a log during scanning.

    Blank draft projections (``sessionListMetadata.blank=true``) are not
    counted as sessions. ``home`` may be either the DSH home (~/.dsh) or the
    user home; the latter is detected so a single
    ``SessionIndex(home=Path.home())`` works for all adapters.
    """
    dsh_home = home / ".dsh" if (home / ".dsh").is_dir() else home
    sessions = dsh_home / "sessions"
    projections = dsh_home / "storages" / "session_projcache" / "sessions"
    out: list[SessionRecord] = []

    for path in sorted(projections.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        record = doc.get("record") if isinstance(doc, dict) else None
        rows = record.get("rows") if isinstance(record, dict) else None
        if not isinstance(rows, dict):
            continue
        if _dsh_projection_is_blank(rows):
            # A DSH draft projection is not a session: omit it instead of
            # emitting a bogus metadata/unreadable record.
            continue
        raw_id = path.stem
        if not id_matches("dsh", raw_id):
            continue
        cid = canonical_id("dsh", raw_id)
        identity = record.get("identity", {}) if isinstance(record, dict) else {}
        title = _title_from_rows(rows)
        log = _find_log(sessions, cid)
        fidelity = "full" if log is not None else "metadata"
        rec = SessionRecord(
            agent="dsh",
            canonical_id=cid,
            alias_ids=aliases("dsh", cid),
            title=title,
            workspace=_workspace_from_rows(rows),
            created_at=_utc(identity.get("createdAt")),
            updated_at=_utc(rows.get("sessionListMetadata", {}).get("val", {}).get("lastPromptAt")),
            fidelity=fidelity,
            body_available=log is not None,
            readable_fields=["title", "cwd", "messages"] if log else ["title", "cwd"],
            supported_scopes=list(SUPPORTED_SCOPES.get(fidelity, ())),
            state="active" if log else "unreadable",
            degraded=(title is None),
        )
        if log is not None:
            rec.parts.append(_part(log, "primary"))
            rec.primary_location = str(log)
        out.append(rec)
    return out


def enumerate_orca(home: Path) -> list[SessionRecord]:
    """Metadata-only adapter for Orca's session-domain SQLite database.

    Orca keeps its own session records in
    `%APPDATA%/Orca/agent-session-domain.db` (table `agent_session_records`).
    The database is opened read-only; message bodies belong to the provider
    (Claude / CodeBuddy) and are not exposed here, so records are metadata-only.
    """
    import sqlite3

    override = os.environ.get("FUNCTION_BRIDGE_ORCA_DB")
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    candidates.append(home / "AppData" / "Roaming" / "Orca" / "agent-session-domain.db")
    # Only fall back to the process APPDATA for the real user home so tests
    # (and alternate homes) never read the live machine's Orca database.
    try:
        real_home = Path.home()
    except Exception:
        real_home = None
    appdata = os.environ.get("APPDATA")
    if appdata and real_home is not None and home.resolve() == real_home.resolve():
        candidates.append(Path(appdata) / "Orca" / "agent-session-domain.db")
    db_path = next((p for p in candidates if p.is_file()), None)
    if db_path is None:
        return []
    rows: list[Any] = []
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        rows = list(con.execute("SELECT session_id, record_json FROM agent_session_records"))
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    out: list[SessionRecord] = []
    for session_id, record_json in rows:
        if not isinstance(session_id, str) or not id_matches("orca", session_id):
            continue
        try:
            doc = json.loads(record_json) if isinstance(record_json, str) else {}
        except ValueError:
            doc = {}
        if not isinstance(doc, dict):
            doc = {}
        cid = canonical_id("orca", session_id)
        location = doc.get("location") if isinstance(doc.get("location"), dict) else {}
        workspace = None
        ws = location.get("workspaceId")
        if isinstance(ws, str) and ws:
            workspace = ws.split("::", 1)[1] if "::" in ws else ws
        title = doc.get("conversationName")
        if not isinstance(title, str) or not title.strip():
            title = None
        out.append(SessionRecord(
            agent="orca",
            canonical_id=cid,
            alias_ids=aliases("orca", cid),
            title=title,
            workspace=workspace,
            created_at=_utc(doc.get("createdAt")),
            updated_at=_utc(doc.get("updatedAt")),
            fidelity="metadata",
            body_available=False,
            readable_fields=["title", "cwd"],
            supported_scopes=list(SUPPORTED_SCOPES["metadata"]),
            state="unreadable",
            format_version=str(doc.get("schemaVersion")) if doc.get("schemaVersion") is not None else None,
            degraded=True,
            primary_location=str(db_path),
        ))
    return out


def _title_from_rows(rows: dict[str, Any]) -> str | None:
    for key in ("title", "titleInput"):
        row = rows.get(key)
        if isinstance(row, dict):
            val = row.get("val")
            if isinstance(val, str) and val.strip():
                return val.strip()[:200]
            if isinstance(val, dict):
                first = val.get("first")
                if isinstance(first, dict) and isinstance(first.get("text"), str):
                    return first["text"].strip()[:200]
    return None


def _workspace_from_rows(rows: dict[str, Any]) -> str | None:
    for key in ("workspace", "cwd", "workingDirectory"):
        row = rows.get(key)
        if isinstance(row, dict) and isinstance(row.get("val"), str):
            return row["val"]
    return None


def _find_log(sessions: Path, canonical: str) -> Path | None:
    for name in (canonical, "session-" + canonical):
        for candidate in sessions.glob(f"*/{name}/session.v4.jsonl.zstd"):
            return candidate
    return None


# ---- index (single writer, in-memory + atomic snapshot) ---------------------

class SessionIndex:
    """Single-writer metadata index. Only the bridge process writes it."""

    def __init__(self, root: Path, home: Path) -> None:
        self.root = Path(root)
        self.home = Path(home)
        self.path = self.root / "session-index.json"
        self.records: dict[tuple[str, str], SessionRecord] = {}
        self._fingerprints: dict[tuple[str, str], tuple[tuple[int, int, int, str], ...]] = {}
        self._tombstones: set[tuple[str, str]] = set()
        # Optional bridge-owned Trae cloud snapshot dir (<database>/trae/cloud).
        self.trae_cloud_dir: Path | None = None
        # Optional bridge-owned WorkBuddy cloud dir (<database>/workbuddy/cloud).
        self.workbuddy_cloud_dir: Path | None = None
        # HTTP request threads read the index while the watcher/ingest thread
        # refreshes it; every mutation and iteration goes through this lock.
        self._lock = threading.RLock()

    def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(doc, dict):
            return
        # to_dict() emits camelCase for the public wire shape; map it back
        # to the dataclass' snake_case fields on load.
        wire_to_field = {
            "canonicalSessionId": "canonical_id",
            "aliasIds": "alias_ids",
            "aliases": "alias_ids",
            "createdAt": "created_at",
            "updatedAt": "updated_at",
            "messageCount": "message_count",
            "summarizedTurns": "summarized_turns",
            "bodyAvailable": "body_available",
            "readableFields": "readable_fields",
            "supportedScopes": "supported_scopes",
            "formatVersion": "format_version",
            "primaryLocation": "primary_location",
        }
        fields = set(SessionRecord.__dataclass_fields__)
        with self._lock:
            for row in doc.get("records", []):
                if not isinstance(row, dict):
                    continue
                try:
                    kwargs: dict[str, Any] = {}
                    for key, value in row.items():
                        name = wire_to_field.get(key, key)
                        if name in fields and name != "parts":
                            kwargs[name] = value
                    rec = SessionRecord(**kwargs)
                    rec.parts = [
                        SessionPart(**{
                            k: v for k, v in p.items()
                            if k in set(SessionPart.__dataclass_fields__)
                        })
                        for p in row.get("parts", []) if isinstance(p, dict)
                    ]
                    self.records[(rec.agent, rec.canonical_id)] = rec
                    self._fingerprints[(rec.agent, rec.canonical_id)] = tuple(
                        _fingerprint(p) for p in rec.parts
                    )
                except (TypeError, ValueError):
                    continue
            self._tombstones = {
                (str(t.get("agent")), str(t.get("canonicalId")))
                for t in doc.get("tombstones", []) if isinstance(t, dict)
            }

    def refresh(self, agents: Iterable[str] | None = None) -> dict[str, Any]:
        """Re-enumerate selected agents, keeping tombstones for vanished ids.

        Enumeration (file IO) happens outside the lock; only the in-memory
        record swap is serialised so request threads never see a half-updated
        dict and never iterate while it changes.
        """
        wanted = tuple(agents or AGENT_IDS)
        enumerated: dict[str, list[SessionRecord]] = {}
        for agent in wanted:
            enumerated[agent] = (enumerate_dsh(self.home) if agent == "dsh"
                                 else self._enumerate_agent(agent))
        stats = {"scanned": 0, "added": 0, "updated": 0, "tombstoned": 0, "unchanged": 0}
        with self._lock:
            seen: set[tuple[str, str]] = set()
            for agent in wanted:
                rows = enumerated.get(agent, [])
                for rec in rows:
                    key = (agent, rec.canonical_id)
                    seen.add(key)
                    fp = tuple(_fingerprint(p) for p in rec.parts)
                    old_fp = self._fingerprints.get(key)
                    if key in self._tombstones:
                        self._tombstones.discard(key)
                        self.records[key] = rec
                        self._fingerprints[key] = fp
                        stats["added"] += 1
                        continue
                    if key in self.records and old_fp == fp:
                        stats["unchanged"] += 1
                        continue
                    existed = key in self.records
                    self.records[key] = rec
                    self._fingerprints[key] = fp
                    stats["updated" if existed else "added"] += 1
                stats["scanned"] += len(rows)
            for key in list(self.records):
                if key[0] in wanted and key not in seen:
                    del self.records[key]
                    self._fingerprints.pop(key, None)
                    self._tombstones.add(key)
                    stats["tombstoned"] += 1
        return stats

    def _enumerate_agent(self, agent: str) -> list[SessionRecord]:
        # NDJSON adapters take the USER home (~), while DSH adapter takes
        # either ~/.dsh or ~. Derive the user home consistently.
        user_home = self.home.parent if self.home.name == ".dsh" else self.home
        rows: list[SessionRecord] = []
        if agent == "orca":
            return enumerate_orca(user_home)
        for profile in NDJSON_PROFILES:
            if profile.agent == agent:
                rows.extend(enumerate_json_profile(user_home, profile))
        if agent == "trae" and self.trae_cloud_dir is not None:
            # Cloud snapshots carry full messages; they win over a local
            # turn-summary record with the same id.
            cloud = {rec.canonical_id: rec
                     for rec in enumerate_trae_cloud(self.trae_cloud_dir)}
            merged = [cloud.pop(rec.canonical_id, rec) for rec in rows]
            merged.extend(cloud.values())
            rows = merged
        if agent == "workbuddy" and self.workbuddy_cloud_dir is not None:
            cloud = {rec.canonical_id: rec
                     for rec in enumerate_workbuddy_cloud(self.workbuddy_cloud_dir)}
            merged = [cloud.pop(rec.canonical_id, rec) for rec in rows]
            merged.extend(cloud.values())
            rows = merged
        return rows

    def save(self) -> None:
        """Atomic snapshot write (single writer; readers only see whole files)."""
        self.root.mkdir(parents=True, exist_ok=True)
        with self._lock:
            records = [r.to_dict() for r in self.records.values()]
            tombstones = [{"agent": a, "canonicalId": c}
                          for a, c in sorted(self._tombstones)]
        doc = {
            "version": 1,
            "savedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "records": records,
            "tombstones": tombstones,
        }
        temp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, self.path)

    # ---- thread-safe bulk helpers (used by LocalDatabase) -------------------

    def put_record(self, rec: SessionRecord) -> None:
        with self._lock:
            key = (rec.agent, rec.canonical_id)
            self.records[key] = rec
            self._fingerprints[key] = tuple(_fingerprint(p) for p in rec.parts)

    def set_tombstones(self, tombstones: Iterable[tuple[str, str]]) -> None:
        with self._lock:
            self._tombstones = set(tombstones)

    def records_snapshot(self) -> list[SessionRecord]:
        with self._lock:
            return list(self.records.values())

    def tombstones_snapshot(self) -> set[tuple[str, str]]:
        with self._lock:
            return set(self._tombstones)

    def query(self, *, agent: str | None = None, workspace: str | None = None,
              query: str | None = None, limit: int = 50) -> list[SessionRecord]:
        """Pure in-memory metadata filter; never touches source files."""
        q = (query or "").strip().lower()
        out: list[SessionRecord] = []
        with self._lock:
            records = list(self.records.values())
        for rec in records:
            if rec.state == "deleted":
                continue
            if agent and rec.agent != agent:
                continue
            if workspace and (rec.workspace or "") != workspace:
                continue
            if q and not any(q in str(v or "").lower()
                             for v in (rec.title, rec.canonical_id, rec.workspace)):
                continue
            out.append(rec)
        out.sort(key=lambda r: (r.updated_at or "", r.canonical_id), reverse=True)
        return out[:max(1, min(limit, 500))]

    def get(self, agent: str, session_id: str) -> SessionRecord | None:
        """Exact lookup by canonical id or any alias."""
        with self._lock:
            key = (agent, canonical_id(agent, session_id))
            rec = self.records.get(key)
            if rec is not None:
                return rec
            for rec in self.records.values():
                if rec.agent == agent and session_id in rec.alias_ids:
                    return rec
        return None


__all__ = [
    "AGENT_IDS", "ID_PATTERNS", "FIDELITIES", "NDJSON_PROFILES",
    "JsonProfile", "SessionPart", "SessionRecord", "SessionIndex",
    "canonical_id", "aliases", "id_matches", "fidelity_rank",
    "SUPPORTED_SCOPES", "enumerate_json_profile", "enumerate_trae_cloud",
    "enumerate_workbuddy_cloud", "enumerate_dsh",
    "enumerate_orca",
]
