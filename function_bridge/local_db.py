"""Folder-backed local database for cross-agent session records.

Why a folder, not a single file / SQLite:

- Classification is structural: one directory per agent, so ``agent=`` queries,
  ``agents[]`` counts and per-agent allowlists all map onto a real path.
- No schema/format coupling with any agent's own storage (the design review
  explicitly rejected reading Orca's ``session-search.sqlite`` as a backend).
- Every file is an atomic whole-file replace, so a reader never sees a torn
  record, and the writer never needs a transaction log.

Layout (``<database>/``)::

    manifest.json          version, classification counts, ingest history, trigger config
    ingest-log.jsonl       one JSON line per ingest (append-only audit)
    <agent>/               dsh | workbuddy | codebuddy | trae | orca
      meta.json            metadata records of THIS agent only
      sessions/
        <canonicalId>.json normalised body cache (NDJSON agents only)

Write policy (the point of this module):

- **Access may update the database.** A cache read is pure (no writes). A cache
  miss reads the agent's source files and immediately writes that session back
  into the database, so the next access is a hit. Oversized / partial bodies
  are never cached (a hit must never look like a complete answer when it is
  not); those go to ``pending`` instead.
- **Bulk ingest is triggered when any agent launches**, not on an idle timer.
  ``AgentLaunchWatcher`` watches process + storage-root signals and calls
  ``ingest()`` on a launch event (with a debounce interval).
- ``ingest()`` is the single bulk writer and the only place that calls
  ``SessionIndex.refresh()`` for all agents after startup.

DSH body is deliberately NOT cached: its logs are zstd multi-frame and belong
to the v1 ``read_driver`` path. DSH still gets a classified ``meta.json`` and
is fully covered by ``/v2/sessions``. Caching the zstd log as NDJSON would
silently corrupt the events, which the fidelity contract forbids.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .session_index import AGENT_IDS, SessionIndex, SessionPart, SessionRecord, _fingerprint

try:  # package import vs direct execution
    from .session_index import canonical_id  # noqa: F401
except ImportError:  # pragma: no cover
    from session_index import canonical_id  # noqa: F401


VERSION = 2
DEFAULT_MIN_INTERVAL = 60.0       # debounce: at most one launch ingest per minute
DEFAULT_TICK = 5.0                # launch watcher poll interval
DEFAULT_REARM_GRACE = 30.0        # keep watching this long after a lazy re-arm
DEFAULT_CACHE_MAX_EVENTS = 2000   # beyond this, do not cache the body at all
DEFAULT_CACHE_SCAN_CAP = 8 * 1024 * 1024

# Process-name hints for "an agent has launched". Matching is case-insensitive
# on the executable name without extension, and can be overridden with the
# FUNCTION_BRIDGE_AGENT_PROCESSES env var ("agent=name,name;agent2=name").
AGENT_PROCESS_HINTS: dict[str, tuple[str, ...]] = {
    "dsh": ("dsh-tui", "deepseek harness", "dsh"),
    "workbuddy": ("workbuddy-app", "workbuddy", "workbuddy-cu", "workbuddy-cua"),
    "codebuddy": ("codebuddy", "codebuddy-app"),
    "trae": ("trae cn", "trae", "traecn"),
    "orca": ("orca", "orca-app"),
}

# Storage roots whose mtime changing is also a launch/activity signal.
AGENT_ROOT_HINTS: dict[str, tuple[str, ...]] = {
    "dsh": (".dsh", ".dsh-tui"),
    "workbuddy": (".workbuddy",),
    "codebuddy": (".codebuddy",),
    "trae": (".trae-cn",),
    "orca": (".orca",),
}


def _windows_processes() -> dict[str, set[int]]:
    """ProcessName(stem, lowercase) -> {pid} via Toolhelp32, stdlib only."""
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    invalid = ctypes.c_void_p(-1).value
    if not snap or snap == invalid:
        return {}
    entry = PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(entry)
    out: dict[str, set[int]] = {}
    ok = k32.Process32FirstW(snap, ctypes.byref(entry))
    while ok:
        name = entry.szExeFile.rsplit(".", 1)[0].lower()
        out.setdefault(name, set()).add(int(entry.th32ProcessID))
        ok = k32.Process32NextW(snap, ctypes.byref(entry))
    k32.CloseHandle(snap)
    return out


def process_snapshot() -> dict[str, set[int]]:
    """Best-effort process snapshot; empty on unsupported platforms."""
    if os.name == "nt":
        try:
            return _windows_processes()
        except Exception:
            return {}
    out: dict[str, set[int]] = {}
    try:
        for path in Path("/proc").glob("[0-9]*/comm"):
            try:
                name = path.read_text(encoding="utf-8").strip().lower()
                out.setdefault(name, set()).add(int(path.parent.name))
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    return out


def agent_pids(snapshot: dict[str, set[int]]) -> dict[str, set[int]]:
    hints = dict(AGENT_PROCESS_HINTS)
    override = os.environ.get("FUNCTION_BRIDGE_AGENT_PROCESSES", "")
    for chunk in override.split(";"):
        if "=" in chunk:
            agent, names = chunk.split("=", 1)
            hints[agent.strip()] = tuple(n.strip().lower() for n in names.split(",") if n.strip())
    out: dict[str, set[int]] = {agent: set() for agent in AGENT_IDS}
    for agent, names in hints.items():
        for name in names:
            if name in snapshot:
                out.setdefault(agent, set()).update(snapshot[name])
    return out


def agent_root_stamps(home: Path) -> dict[str, int]:
    """Latest mtime_ns among an agent's known storage roots (cheap stat)."""
    stamps: dict[str, int] = {}
    for agent, suffixes in AGENT_ROOT_HINTS.items():
        newest = 0
        for suffix in suffixes:
            path = home / suffix
            try:
                newest = max(newest, path.stat().st_mtime_ns)
            except OSError:
                continue
        if agent == "orca":
            appdata = os.environ.get("APPDATA")
            if appdata:
                try:
                    newest = max(newest, Path(appdata).joinpath("Orca").stat().st_mtime_ns)
                except OSError:
                    pass
        stamps[agent] = newest
    return stamps


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def normalise_event(agent: str, row: dict[str, Any], fidelity: str = "full") -> dict[str, Any]:
    """Map an agent-specific NDJSON row to the common event shape.

    Extracted from ``Bridge._normalise_agent_event`` so the launch-triggered
    ingestor and the live read fallback produce byte-identical events.
    """
    event: dict[str, Any] = {
        "agent": agent,
        "id": row.get("id") or row.get("message_id"),
        "role": row.get("role") or row.get("type"),
        "at": row.get("timestamp") or row.get("message_summary_time"),
    }
    if agent == "trae" or fidelity == "turn-summary":
        event["type"] = "summary"
        event["intent"] = row.get("intent")
        event["actions"] = row.get("actions") or []
        event["outcome"] = row.get("outcome")
        event["learnings"] = row.get("learned") or []
        return event
    content = row.get("content")
    if isinstance(content, list):
        texts = [part.get("text", "") for part in content
                 if isinstance(part, dict) and part.get("type") == "text"
                 and isinstance(part.get("text"), str)]
        event["text"] = "\n".join(texts)
    elif isinstance(row.get("text"), str):
        event["text"] = row["text"]
    return event


def collect_events(record: SessionRecord, max_scan_bytes: int = DEFAULT_CACHE_SCAN_CAP
                   ) -> tuple[list[dict[str, Any]], int, bool, str | None]:
    """Read + normalise a session's NDJSON parts (bounded, on miss/ingest only)."""
    events: list[dict[str, Any]] = []
    scanned = 0
    partial_last_line = False
    truncated_by: str | None = None
    locations = [p.location for p in record.parts if p.role in {"primary", "snapshot"}]
    if not locations:
        locations = [record.primary_location] if record.primary_location else []
    for location in locations:
        path = Path(location)
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if scanned >= max_scan_bytes:
                        truncated_by = "scanCap"
                        break
                    scanned += len(line.encode("utf-8", errors="replace"))
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        partial_last_line = True
                        continue
                    if not isinstance(row, dict):
                        continue
                    events.append(normalise_event(record.agent, row, record.fidelity))
        except OSError:
            continue
        if truncated_by:
            break
    return events, scanned, partial_last_line, truncated_by


def _safe_name(canonical: str) -> str:
    """Ids are validated by the adapters, but never let a path escape the dir."""
    return "".join(ch for ch in canonical if ch.isalnum() or ch in "-_.")


class LocalDatabase:
    """Classified folder database + the single writer for it."""

    def __init__(self, root: Path, index: SessionIndex, *,
                 cache_max_events: int = DEFAULT_CACHE_MAX_EVENTS,
                 cache_scan_cap: int = DEFAULT_CACHE_SCAN_CAP) -> None:
        self.root = Path(root)
        self.index = index
        self.cache_max_events = max(1, cache_max_events)
        self.cache_scan_cap = max(0, cache_scan_cap)
        self.manifest_path = self.root / "manifest.json"
        self.log_path = self.root / "ingest-log.jsonl"
        self._lock = threading.Lock()
        self._pending: set[tuple[str, str]] = set()
        self._dirty = True
        self._writer_busy = False
        self.last_activity = 0.0            # epoch of last HTTP request (0 = never)
        self.last_ingest_at = 0.0
        self.ingest_count = 0
        self.trigger_config: dict[str, Any] = {"mode": "on-agent-launch"}
        self.launch_watch = "disabled"      # disabled | running | stopped-no-agents
        self.last_exit_ingest_at: str | None = None
        self._on_activity: Callable[[], None] | None = None

    # ---- layout -------------------------------------------------------------

    def ensure_layout(self) -> None:
        """Create the classified directory skeleton (structure, not data)."""
        self.root.mkdir(parents=True, exist_ok=True)
        for agent in AGENT_IDS:
            (self.root / agent / "sessions").mkdir(parents=True, exist_ok=True)

    def agent_dir(self, agent: str) -> Path:
        return self.root / agent

    def meta_path(self, agent: str) -> Path:
        return self.agent_dir(agent) / "meta.json"

    def session_path(self, agent: str, session_id: str) -> Path:
        return self.agent_dir(agent) / "sessions" / (_safe_name(session_id) + ".json")

    # ---- load (read-only) ---------------------------------------------------

    def load_into_index(self) -> bool:
        """Populate the in-memory index from the classified meta.json files.

        Returns True when at least one agent's metadata was loaded. When the
        database is fresh, the caller may fall back to an old single-file
        ``session-index.json`` snapshot so migration is lossless.
        """
        loaded = False
        fields = set(SessionRecord.__dataclass_fields__)
        wire_to_field = {
            "canonicalSessionId": "canonical_id", "aliasIds": "alias_ids",
            "aliases": "alias_ids", "createdAt": "created_at",
            "updatedAt": "updated_at", "messageCount": "message_count",
            "summarizedTurns": "summarized_turns", "bodyAvailable": "body_available",
            "readableFields": "readable_fields", "supportedScopes": "supported_scopes",
            "formatVersion": "format_version", "primaryLocation": "primary_location",
        }
        for agent in AGENT_IDS:
            path = self.meta_path(agent)
            if not path.is_file():
                continue
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rows = doc.get("records", []) if isinstance(doc, dict) else []
            for row in rows:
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
                        SessionPart(**{k: v for k, v in p.items()
                                      if k in set(SessionPart.__dataclass_fields__)})
                        for p in row.get("parts", []) if isinstance(p, dict)
                    ]
                    key = (rec.agent, rec.canonical_id)
                    self.index.records[key] = rec
                    self.index._fingerprints[key] = tuple(_fingerprint(p) for p in rec.parts)
                except (TypeError, ValueError):
                    continue
            loaded = True
        try:
            doc = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = {}
        if isinstance(doc, dict):
            self.index._tombstones = {
                (str(t.get("agent")), str(t.get("canonicalId")))
                for t in doc.get("tombstones", []) if isinstance(t, dict)
            }
            stamp = doc.get("lastIngestAt")
            if isinstance(stamp, str):
                try:
                    self.last_ingest_at = datetime.fromisoformat(
                        stamp.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    pass
            self.ingest_count = int(doc.get("ingestCount", 0) or 0)
            self._dirty = not bool(doc.get("lastIngestAt"))
        return loaded

    def read_cached(self, agent: str, session_id: str) -> dict[str, Any] | None:
        """Read a cached body WITHOUT touching the agent's source storage."""
        path = self.session_path(agent, session_id)
        if not path.is_file():
            return None
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(doc, dict) or not isinstance(doc.get("events"), list):
            return None
        return doc

    # ---- read-side signalling ----------------------------------------------

    def note_activity(self) -> None:
        self.last_activity = time.time()
        # Any HTTP activity can lazily re-arm the launch watcher after it
        # stopped because every agent had exited.
        callback = self._on_activity
        if callback is not None:
            try:
                callback()
            except Exception:
                pass

    def mark_pending(self, agent: str, session_id: str) -> None:
        """A read could not be cached; retry at the next launch-triggered ingest."""
        with self._lock:
            self._pending.add((agent, session_id))
            self._dirty = True

    def request_ingest(self) -> None:
        """Ask for a bulk ingest (e.g. after migrating an old snapshot)."""
        with self._lock:
            self._dirty = True

    def needs_ingest(self) -> bool:
        with self._lock:
            return self._dirty or bool(self._pending)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    # ---- the single writer --------------------------------------------------

    def save_meta(self, agents: Iterable[str] | None = None) -> dict[str, int]:
        """Write one meta.json per agent (classification preserved on disk).

        ``agents`` narrows the write to the agents touched by an on-access
        update; a bulk ingest writes all of them.
        """
        wanted = set(agents) if agents is not None else set(AGENT_IDS)
        grouped: dict[str, list[dict[str, Any]]] = {agent: [] for agent in wanted}
        for rec in self.index.records.values():
            if rec.agent in grouped:
                grouped[rec.agent].append(rec.to_dict())
        counts: dict[str, int] = {}
        for agent, rows in grouped.items():
            rows.sort(key=lambda r: r.get("canonicalSessionId") or "")
            _atomic_json(self.meta_path(agent), {
                "agent": agent,
                "savedAt": utc_now(),
                "count": len(rows),
                "records": rows,
            })
            counts[agent] = len(rows)
        self._prune_sessions(grouped, agents=wanted)
        return counts

    def _prune_sessions(self, grouped: dict[str, list[dict[str, Any]]],
                        agents: set[str] | None = None) -> None:
        live = {agent: {r.get("canonicalSessionId") for r in rows}
                for agent, rows in grouped.items()}
        for agent in (agents or set(AGENT_IDS)):
            directory = self.agent_dir(agent) / "sessions"
            if not directory.is_dir():
                continue
            for path in directory.glob("*.json"):
                if path.stem not in live.get(agent, set()):
                    try:
                        path.unlink()
                    except OSError:
                        pass

    def ingest(self, *, reason: str = "agent-launch",
               agents: Iterable[str] | None = None,
               force_body: bool = False,
               detected: Iterable[str] | None = None) -> dict[str, Any]:
        """Bulk writer: refresh the index and re-cache classified bodies.

        Triggered on an agent launch, ``--ingest-now`` or an explicit
        ``POST /v2/database/ingest``. Never called from a read path (reads use
        ``update_on_access`` instead).
        """
        signals = sorted(set(detected or []))
        with self._lock:
            if self._writer_busy:
                return {"skipped": "ingest_in_progress"}
            self._writer_busy = True
        try:
            started = time.time()
            wanted = tuple(agents or AGENT_IDS)
            stats = self.index.refresh(agents=wanted)
            counts = self.save_meta()
            cached = 0
            skipped = 0
            for rec in self.index.records.values():
                if rec.agent not in wanted or rec.agent == "dsh":
                    continue
                # Cache by fidelity, NOT body_available: a turn-summary agent
                # (TRAE) has no raw messages but its normalised summary events
                # are exactly what a read should return from the database.
                if rec.fidelity in {"none", "metadata"}:
                    continue
                path = self.session_path(rec.agent, rec.canonical_id)
                if path.is_file() and not force_body and not self._cache_stale(rec, path):
                    continue
                events, scanned, partial, truncated = collect_events(rec, self.cache_scan_cap)
                if len(events) > self.cache_max_events or truncated == "scanCap" or partial:
                    # Never cache a partial body: a cache hit must not silently
                    # look like a complete answer. The live read fallback still
                    # serves the full (bounded) source.
                    skipped += 1
                    continue
                _atomic_json(path, {
                    "agent": rec.agent,
                    "canonicalSessionId": rec.canonical_id,
                    "fidelity": rec.fidelity,
                    "cachedAt": utc_now(),
                    "partsFingerprint": [list(_fingerprint(p)) for p in rec.parts],
                    "scannedBytes": scanned,
                    "partialLastLine": partial,
                    "truncatedBy": truncated,
                    "events": events,
                })
                cached += 1
            now = time.time()
            self.last_ingest_at = now
            self.ingest_count += 1
            manifest = {
                "version": VERSION,
                "database": str(self.root),
                "classification": "by-agent-directory",
                "agents": counts,
                "totalRecords": sum(counts.values()),
                "bodyCachePolicy": "ndjson-agents-only",
                "cacheMaxEvents": self.cache_max_events,
                "trigger": dict(self.trigger_config),
                "lastIngestAt": utc_now(),
                "ingestCount": self.ingest_count,
                "lastStats": {**stats, "bodyCached": cached, "bodySkipped": skipped,
                              "reason": reason, "detected": signals},
                "tombstones": [
                    {"agent": a, "canonicalId": c}
                    for a, c in sorted(self.index._tombstones)
                ],
            }
            _atomic_json(self.manifest_path, manifest)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "at": utc_now(), "reason": reason, "durationMs": round((now - started) * 1000, 1),
                    "refresh": stats, "bodyCached": cached, "bodySkipped": skipped,
                    "agents": counts, "detected": signals,
                }, ensure_ascii=False) + "\n")
            with self._lock:
                self._pending.clear()
                self._dirty = False
            return {**stats, "bodyCached": cached, "bodySkipped": skipped,
                    "agents": counts, "reason": reason, "detected": signals}
        finally:
            with self._lock:
                self._writer_busy = False

    def _cache_stale(self, rec: SessionRecord, path: Path) -> bool:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        return doc.get("partsFingerprint") != [list(_fingerprint(p)) for p in rec.parts]

    def _log(self, row: dict[str, Any]) -> None:
        try:
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _touch_manifest(self, **fields: Any) -> None:
        try:
            doc = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = {}
        if not isinstance(doc, dict):
            doc = {}
        doc.update(fields)
        _atomic_json(self.manifest_path, doc)

    def update_on_access(self, agent: str, rec: SessionRecord,
                         events: list[dict[str, Any]], *, scanned: int = 0,
                         partial: bool = False,
                         truncated: str | None = None) -> bool:
        """Write a cache miss straight back into the database (access-time update).

        Also refreshes only that agent's ``meta.json``, so a newly created
        session becomes visible to ``/v2/sessions`` on the very access that
        discovered it. Returns False (and defers to the launch ingest) when
        the body is too large or incomplete.
        """
        key = (agent, rec.canonical_id)
        if (agent == "dsh" or len(events) > self.cache_max_events
                or truncated == "scanCap" or partial):
            with self._lock:
                self._pending.add(key)
                self._dirty = True
            return False
        with self._lock:
            if self._writer_busy:
                self._pending.add(key)
                self._dirty = True
                return False
            self._writer_busy = True
        try:
            stats = self.index.refresh(agents=[agent])
            self.save_meta(agents=[agent])
            current = self.index.get(agent, rec.canonical_id) or rec
            _atomic_json(self.session_path(agent, rec.canonical_id), {
                "agent": agent,
                "canonicalSessionId": rec.canonical_id,
                "fidelity": current.fidelity,
                "cachedAt": utc_now(),
                "cachedBy": "on-access",
                "partsFingerprint": [list(_fingerprint(p)) for p in current.parts],
                "scannedBytes": scanned,
                "partialLastLine": partial,
                "truncatedBy": truncated,
                "events": events,
            })
            self.last_ingest_at = time.time()
            self._log({"at": utc_now(), "reason": "on-access", "agent": agent,
                       "sessionId": rec.canonical_id, "events": len(events),
                       "refresh": stats})
            self._touch_manifest(
                lastIngestAt=utc_now(),
                lastOnAccess=utc_now(),
                lastStats={"reason": "on-access", "agent": agent,
                           "sessionId": rec.canonical_id, **stats},
            )
            with self._lock:
                self._pending.discard(key)
            return True
        finally:
            with self._lock:
                self._writer_busy = False

    # ---- observability ------------------------------------------------------

    def status(self) -> dict[str, Any]:
        counts = {}
        for agent in AGENT_IDS:
            path = self.meta_path(agent)
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                counts[agent] = int(doc.get("count", 0))
            except (OSError, ValueError):
                counts[agent] = 0
        body_files = sum(1 for a in AGENT_IDS
                         for _ in (self.agent_dir(a) / "sessions").glob("*.json"))
        return {
            "root": str(self.root),
            "version": VERSION,
            "classification": "by-agent-directory",
            "agents": counts,
            "totalRecords": sum(counts.values()),
            "bodyCacheFiles": body_files,
            "pending": self.pending_count(),
            "lastIngestAt": datetime.fromtimestamp(self.last_ingest_at, timezone.utc
                                                   ).isoformat().replace("+00:00", "Z")
                           if self.last_ingest_at else None,
            "ingestCount": self.ingest_count,
            "trigger": dict(self.trigger_config),
            "launchWatch": self.launch_watch,
            "lastExitIngestAt": self.last_exit_ingest_at,
        }


class AgentLaunchWatcher:
    """Triggers ingest on agent launch and tears itself down on agent exit.

    Signals compared each tick:
      1. **process**: new PIDs for an agent's process-name hints vs the last
         snapshot -- direct evidence of a launch;
      2. **storage root**: mtime of the agent's known roots changing -- a weak
         signal that only marks work pending, never triggers an ingest alone.

    Lifecycle (no ``--exit-with-agents`` flag needed):
      - agent exit -> one final ``reason=agent-exit`` ingest for that agent,
        then its update activity is dropped from the deferred set;
      - when NO agent process remains and nothing is pending, the watcher
        thread ends itself, so no update thread stays resident;
      - any later HTTP activity re-arms it (``note_activity`` ->
        ``ensure_running``), so an agent restarting is still seen as a launch.
    """

    def __init__(self, db: LocalDatabase, home: Path, *,
                 min_interval: float = DEFAULT_MIN_INTERVAL,
                 tick: float = DEFAULT_TICK,
                 rearm_grace: float = DEFAULT_REARM_GRACE) -> None:
        self.db = db
        self.home = Path(home)
        self.min_interval = float(min_interval)
        self.tick = max(0.05, float(tick))
        self.rearm_grace = max(0.0, float(rearm_grace))
        self.db.trigger_config = {
            "mode": "on-agent-launch",
            "exitPolicy": "final-ingest-then-stop",
            "minIntervalSec": self.min_interval,
            "tickSec": self.tick,
            "rearmGraceSec": self.rearm_grace,
        }
        self._pids = agent_pids(process_snapshot())
        self._stamps = agent_root_stamps(self.home)
        self._active = {a for a, pids in self._pids.items() if pids}
        self._deferred: set[str] = set()
        self._rearmed_at = 0.0
        self._stop = threading.Event()
        self._finished = False
        self._thread: threading.Thread | None = None

    def detect(self) -> tuple[list[str], list[str]]:
        """Return (launched, exited) agents since the previous snapshot."""
        pids = agent_pids(process_snapshot())
        stamps = agent_root_stamps(self.home)
        launched: list[str] = []
        exited: list[str] = []
        for agent in AGENT_IDS:
            old, new = self._pids.get(agent, set()), pids.get(agent, set())
            if new - old:
                launched.append(agent)
                self._active.add(agent)
            elif old and not new:
                exited.append(agent)
                self._active.discard(agent)
            elif (stamps.get(agent, 0) != self._stamps.get(agent, 0)
                  and new):
                self.db.request_ingest()  # weak signal: pending work only
        self._pids, self._stamps = pids, stamps
        return launched, exited

    def should_finish(self, now: float | None = None) -> bool:
        """All agents gone and no deferred work -> stop the update thread.

        After a lazy re-arm we keep watching for ``rearm_grace`` seconds even
        with no agent alive: an agent that starts right after the HTTP request
        must still be seen as a launch.
        """
        now = time.time() if now is None else now
        if self._rearmed_at and now - self._rearmed_at < self.rearm_grace:
            return False
        return (not self._active and not self._deferred
                and not any(self._pids.values()) and self.db.pending_count() == 0)

    def check(self, now: float | None = None) -> dict[str, Any] | None:
        """One watcher tick; returns the last ingest stats or None."""
        now = time.time() if now is None else now
        launched, exited = self.detect()
        if launched:
            self._rearmed_at = 0.0  # normal lifecycle resumed
        result: dict[str, Any] | None = None

        # 1. Exit: one final ingest for that agent, immediately (an exit is
        #    sparse and must not be swallowed by the launch debounce).
        if exited:
            self._deferred.difference_update(exited)
            result = self.db.ingest(reason="agent-exit", agents=exited,
                                    detected=exited)
            self.db.last_exit_ingest_at = utc_now()

        # 2. First ever population of the database (no prior ingest at all).
        if self.db.last_ingest_at == 0 and self.db.needs_ingest():
            self._deferred.clear()
            result = self.db.ingest(reason="bootstrap", detected=launched)

        # 3. Launch: debounced, deferred signals are never lost.
        self._deferred.update(launched)
        if self._deferred and now - self.db.last_ingest_at >= self.min_interval:
            signals = sorted(self._deferred)
            self._deferred.clear()
            result = self.db.ingest(reason="agent-launch", detected=signals,
                                    agents=signals)
        if result is not None and exited:
            result["exited"] = exited
        return result

    def _loop(self) -> None:
        while not self._stop.wait(self.tick):
            try:
                self.check()
            except Exception as error:  # keep the watcher alive across bad data
                self.db._log({"at": utc_now(), "reason": "launch_watch_error",
                              "error": str(error)})
            if self.should_finish():
                break
        self._finished = True
        stopped_by_user = self._stop.is_set()
        self.db.launch_watch = "stopped" if stopped_by_user else "stopped-no-agents"
        if not stopped_by_user:
            self.db._log({"at": utc_now(), "reason": "launch_watch_stopped",
                          "cause": "no-agent-processes"})

    def start(self) -> threading.Thread:
        self._finished = False
        self.db.launch_watch = "running"
        self._thread = threading.Thread(target=self._loop, name="bridge-agent-launch",
                                        daemon=True)
        self._thread.start()
        return self._thread

    def ensure_running(self) -> bool:
        """Lazy re-arm after a natural stop (called on HTTP activity)."""
        if not self._finished or self._stop.is_set():
            return False
        self.start()
        self._rearmed_at = time.time()
        self.db._log({"at": utc_now(), "reason": "launch_watch_rearmed",
                      "cause": "http-activity"})
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.tick + 1)


def default_database_root() -> Path:
    """``<bridge container>/database`` (sibling of repo/ and tools/)."""
    return Path(__file__).resolve().parents[2] / "database"


__all__ = [
    "LocalDatabase", "AgentLaunchWatcher", "normalise_event", "collect_events",
    "agent_pids", "agent_root_stamps", "process_snapshot",
    "default_database_root", "AGENT_PROCESS_HINTS", "AGENT_ROOT_HINTS",
    "DEFAULT_MIN_INTERVAL", "DEFAULT_TICK", "DEFAULT_REARM_GRACE",
    "DEFAULT_CACHE_MAX_EVENTS",
]
