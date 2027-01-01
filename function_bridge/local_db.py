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
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from .session_index import AGENT_IDS, SessionIndex, SessionPart, SessionRecord, _fingerprint

try:  # package import vs direct execution
    from .session_index import canonical_id  # noqa: F401
    from .read_driver import ReadError as _DshReadError
    from .read_driver import _decompress as _dsh_decompress
    from .read_driver import extract_text as _dsh_extract_text
    from .retrieval import (
        SEARCH_VERSION, rank_documents, tokenize_query,
    )
    from .search_index import (
        CANDIDATE_LIMIT, search_candidates, search_index_status, session_body,
        sync_search_index, token_document_frequency,
    )
except ImportError:  # pragma: no cover
    from session_index import canonical_id  # noqa: F401
    from read_driver import ReadError as _DshReadError
    from read_driver import _decompress as _dsh_decompress
    from read_driver import extract_text as _dsh_extract_text
    from retrieval import (
        SEARCH_VERSION, rank_documents, tokenize_query,
    )
    from search_index import (
        CANDIDATE_LIMIT, search_candidates, search_index_status, session_body,
        sync_search_index, token_document_frequency,
    )


VERSION = 2
DEFAULT_MIN_INTERVAL = 60.0       # debounce: at most one launch ingest per minute
DEFAULT_TICK = 5.0                # launch watcher poll interval
DEFAULT_REARM_GRACE = 30.0        # keep watching this long after a lazy re-arm
DEFAULT_CACHE_MAX_EVENTS = 2000   # beyond this, do not cache the body at all
DEFAULT_CACHE_SCAN_CAP = 8 * 1024 * 1024
# DSH logs are zstd multi-frame; cache only text-bearing events for full-text
# search (reads stay on the v1 read_driver contract). 8000 text events covers
# every locally observed session (max ~1300) with headroom.
DEFAULT_DSH_CACHE_MAX_EVENTS = 8000
DEFAULT_DSH_SCAN_CAP = 64 * 1024 * 1024
DEFAULT_STALE_AFTER = 6 * 3600.0     # warn when the database is older than this
DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_LOG_BACKUPS = 2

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
    # Unique temp name: a fixed ".tmp" collides when two processes (e.g. a
    # live server and --ingest-now) write the same database concurrently.
    temp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


@contextmanager
def _database_write_lock(root: Path, timeout: float = 10.0) -> Iterator[None]:
    """Cross-process advisory lock for writers of one database directory.

    ``--ingest-now`` (or a second server) must not write ``meta.json`` /
    ``manifest.json`` at the same time as the live process. Raises
    ``TimeoutError`` when the lock cannot be taken within ``timeout`` seconds.
    """
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".write.lock"
    handle = lock_path.open("a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.time() + max(0.0, timeout)
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.time() >= deadline:
                    raise TimeoutError("database write lock busy")
                time.sleep(0.05)
        try:
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        handle.close()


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
    if fidelity == "turn-summary":
        event["type"] = "summary"
        event["intent"] = row.get("intent")
        event["actions"] = row.get("actions") or []
        event["outcome"] = row.get("outcome")
        event["learnings"] = row.get("learned") or []
        return event
    content = row.get("content")
    if isinstance(content, list):
        # WorkBuddy/CodeBuddy use input_text/output_text; other agents use text.
        text_part_types = {"text", "input_text", "output_text"}
        texts = [part.get("text", "") for part in content
                 if isinstance(part, dict) and part.get("type") in text_part_types
                 and isinstance(part.get("text"), str)]
        event["text"] = "\n".join(texts)
    elif isinstance(content, str):
        event["text"] = content
    elif isinstance(row.get("text"), str):
        event["text"] = row["text"]
    return event


def _event_time(value: Any) -> float | None:
    """Best-effort epoch seconds for an event's ``at`` field.

    Accepts epoch seconds/milliseconds (int/float/numeric string) and ISO
    strings. Returns ``None`` when the value cannot be interpreted, so callers
    can keep such events in their original order instead of guessing.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            try:
                number = datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
            return number
    # Millisecond timestamps are ~1e12; anything this large is ms, not seconds.
    return number / 1000.0 if number > 1e11 else number


def collect_events(record: SessionRecord, max_scan_bytes: int = DEFAULT_CACHE_SCAN_CAP
                   ) -> tuple[list[dict[str, Any]], int, bool, str | None]:
    """Read + normalise a session's NDJSON parts (bounded, on miss/ingest only).

    The scan budget is enforced while reading, so one oversized line cannot
    blow past ``max_scan_bytes``. A malformed *middle* line is skipped without
    being reported as a partial last line; only a malformed tail counts as
    ``partial_last_line``.
    """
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
                malformed_tail = False
                while True:
                    remaining = max_scan_bytes - scanned
                    if remaining <= 0:
                        # Budget exhausted: only truncated when content remains.
                        if handle.readline(1):
                            truncated_by = "scanCap"
                        break
                    line = handle.readline(remaining + 1)
                    if not line:
                        break
                    line_bytes = len(line.encode("utf-8", errors="replace"))
                    cut_by_budget = line_bytes > remaining and not line.endswith("\n")
                    if cut_by_budget:
                        # A line longer than the remaining budget. It may still
                        # be the complete final line without a trailing newline.
                        try:
                            row = json.loads(line)
                        except ValueError:
                            scanned += line_bytes
                            truncated_by = "scanCap"
                            break
                    elif not line.strip():
                        scanned += line_bytes
                        continue
                    else:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            scanned += line_bytes
                            malformed_tail = True
                            continue
                    scanned += line_bytes
                    malformed_tail = False
                    if not isinstance(row, dict):
                        continue
                    events.append(normalise_event(record.agent, row, record.fidelity))
                if malformed_tail and truncated_by is None:
                    partial_last_line = True
        except OSError:
            continue
        if truncated_by:
            break
    if len(locations) > 1 and events:
        events = _merge_parts_by_time(events)
    return events, scanned, partial_last_line, truncated_by


def collect_tail_events(record: SessionRecord,
                        max_scan_bytes: int = DEFAULT_CACHE_SCAN_CAP
                        ) -> tuple[list[dict[str, Any]], int, bool, str | None]:
    """Read the live tail of a session's NDJSON parts.

    A head scan is capped at ``max_scan_bytes`` (8 MiB by default), so for a
    long session the "last``offset`` events of the scanned prefix are not the
    last events of the session. Reading backwards from EOF keeps ``order=tail``
    honest without raising the budget.
    """
    events: list[dict[str, Any]] = []
    scanned = 0
    partial_first_line = False
    truncated_by: str | None = None
    locations = [p.location for p in record.parts if p.role in {"primary", "snapshot"}]
    if not locations:
        locations = [record.primary_location] if record.primary_location else []
    for location in locations:
        path = Path(location)
        if not path.is_file():
            continue
        remaining = max_scan_bytes - scanned
        if remaining <= 0:
            truncated_by = truncated_by or "scanCap"
            break
        try:
            size = path.stat().st_size
            with path.open("rb") as handle:
                start = max(0, size - remaining)
                handle.seek(start)
                blob = handle.read()
        except OSError:
            continue
        if start > 0:
            # Drop the first, likely partial, line at the seek boundary.
            newline = blob.find(b"\n")
            if newline == -1:
                partial_first_line = True
                scanned += len(blob)
                continue
            blob = blob[newline + 1:]
            truncated_by = truncated_by or "scanCap"
        scanned += len(blob)
        for line in blob.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                events.append(normalise_event(record.agent, row, record.fidelity))
    if len(locations) > 1 and events:
        events = _merge_parts_by_time(events)
    return events, scanned, partial_first_line, truncated_by


def _merge_parts_by_time(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order a multi-part session chronologically.

    Parts are concatenated in path order, and a session's subagent logs are
    often much older than the live tail of the main log, so ``offset``/``tail``
    over the raw concatenation does not line up with real time. Sorting by the
    event timestamp (stable; timestamp-less events keep their relative order at
    the end) makes windows correspond to the timeline again.
    """
    stamped = [_event_time(event.get("at")) for event in events]
    if not any(stamp is not None for stamp in stamped):
        return events
    order = sorted(
        range(len(events)),
        key=lambda index: (stamped[index] is None, stamped[index] or 0.0, index),
    )
    return [events[index] for index in order]


def rotate_log_if_needed(path: Path, max_bytes: int = DEFAULT_LOG_MAX_BYTES,
                         backups: int = DEFAULT_LOG_BACKUPS) -> bool:
    """Size-based rotation for append-only JSONL logs (keep N backups)."""
    try:
        if max_bytes <= 0 or not path.is_file() or path.stat().st_size < max_bytes:
            return False
        for index in range(backups, 0, -1):
            src = path.with_name(path.name + f".{index - 1}") if index > 1 else path
            dst = path.with_name(path.name + f".{index}")
            if src.exists():
                os.replace(src, dst)
        return True
    except OSError:
        return False


def collect_dsh_events(record: SessionRecord,
                       max_scan_bytes: int = DEFAULT_DSH_SCAN_CAP,
                       max_events: int = DEFAULT_DSH_CACHE_MAX_EVENTS
                       ) -> tuple[list[dict[str, Any]], int, bool, str | None]:
    """Read a DSH zstd log and keep only text-bearing events (search cache).

    DSH bodies stay on the v1 `read_driver` path for reads; this cache exists
    so the full-text search index can cover DSH transcripts without re-decompressing
    every log on every query. Only `{agent, seq, type, at, text}` is stored;
    reasoning/tool payloads are intentionally not cached.
    """
    events: list[dict[str, Any]] = []
    path_value = record.primary_location or (
        record.parts[0].location if record.parts else "")
    if not path_value:
        return events, 0, False, "scanCap"
    path = Path(path_value)
    if not path.is_file():
        return events, 0, False, "scanCap"
    try:
        text, compressed, decompressed, encoding = _dsh_decompress(path)
    except (_DshReadError, OSError, ValueError):
        return events, 0, False, "scanCap"
    scanned = int(decompressed or 0)
    partial = False
    truncated: str | None = None
    if max_scan_bytes and decompressed and decompressed > max_scan_bytes:
        text = text[:max_scan_bytes]
        truncated = "scanCap"
    lines = text.splitlines()
    last_index = len(lines) - 1
    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            if idx == last_index:
                partial = True
            continue
        if not isinstance(row, dict):
            continue
        event_text = _dsh_extract_text(row)
        if not event_text:
            continue
        events.append({
            "agent": "dsh",
            "seq": row.get("seq"),
            "type": row.get("type"),
            "at": row.get("time"),
            "text": event_text,
        })
        if len(events) > max_events:
            break
    return events, scanned, partial, truncated


def _safe_name(canonical: str) -> str:
    """Ids are validated by the adapters, but never let a path escape the dir."""
    return "".join(ch for ch in canonical if ch.isalnum() or ch in "-_.")


class LocalDatabase:
    """Classified folder database + the single writer for it."""

    def __init__(self, root: Path, index: SessionIndex, *,
                 cache_max_events: int = DEFAULT_CACHE_MAX_EVENTS,
                 cache_scan_cap: int = DEFAULT_CACHE_SCAN_CAP,
                 dsh_cache_max_events: int = DEFAULT_DSH_CACHE_MAX_EVENTS,
                 dsh_scan_cap: int = DEFAULT_DSH_SCAN_CAP,
                 stale_after: float = DEFAULT_STALE_AFTER,
                 log_max_bytes: int = DEFAULT_LOG_MAX_BYTES) -> None:
        self.root = Path(root)
        self.index = index
        self.cache_max_events = max(1, cache_max_events)
        self.cache_scan_cap = max(0, cache_scan_cap)
        self.dsh_cache_max_events = max(1, dsh_cache_max_events)
        self.dsh_scan_cap = max(0, dsh_scan_cap)
        self.stale_after = max(0.0, float(stale_after))
        self.log_max_bytes = max(0, int(log_max_bytes))
        self.manifest_path = self.root / "manifest.json"
        self.log_path = self.root / "ingest-log.jsonl"
        self.watch_log_path = self.root / "watch-log.jsonl"
        self._lock = threading.Lock()
        self._pending: set[tuple[str, str]] = set()
        self._skips: dict[tuple[str, str], dict[str, Any]] = {}
        self._skips_loaded = False
        self._dirty = True
        self._writer_busy = False
        # Per-process cache of parsed session caches (body text + metadata)
        # keyed by path and invalidated by (mtime_ns, size). Recall workers
        # preload it once so concurrent requests do not each re-read and
        # re-decode the same ~30 MB of session JSON (D04).
        self._search_doc_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
        self.last_activity = 0.0            # epoch of last HTTP request (0 = never)
        self.last_ingest_at = 0.0
        self.ingest_count = 0
        self.trigger_config: dict[str, Any] = {"mode": "on-agent-launch"}
        self.launch_watch = "disabled"      # disabled | running | stopped | stopped-no-agents
        self.last_exit_ingest_at: str | None = None
        self.last_process_exit_ingest_at: str | None = None
        self.last_exit_reason: str | None = None
        self.last_exit_ingest_skipped: bool = False
        self._on_activity: Callable[[], None] | None = None
        # Optional pre-refresh hook that syncs bridge-owned Trae cloud
        # snapshots; enabled by the server when --trae-cloud-import is set.
        self.cloud_sync: Callable[[], dict[str, Any]] | None = None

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
                    self.index.put_record(rec)
                except (TypeError, ValueError):
                    continue
            loaded = True
        try:
            doc = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = {}
        if isinstance(doc, dict):
            self.index.set_tombstones({
                (str(t.get("agent")), str(t.get("canonicalId")))
                for t in doc.get("tombstones", []) if isinstance(t, dict)
            })
            stamp = doc.get("lastIngestAt")
            if isinstance(stamp, str):
                try:
                    self.last_ingest_at = datetime.fromisoformat(
                        stamp.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    pass
            self.ingest_count = int(doc.get("ingestCount", 0) or 0)
            exit_stamp = doc.get("lastExitIngestAt")
            if isinstance(exit_stamp, str):
                self.last_exit_ingest_at = exit_stamp
            self._dirty = not bool(doc.get("lastIngestAt"))
        self._load_skips()
        return loaded

    # ---- skip markers -------------------------------------------------------
    # An uncacheable body (too many events / scanCap / partial tail) is never
    # cached, so without a marker every bulk ingest would re-read up to
    # ``cache_scan_cap`` bytes of the same file again. The marker remembers the
    # fingerprint it failed on; unchanged fingerprints are skipped for free.

    def _skips_path(self, agent: str) -> Path:
        return self.agent_dir(agent) / "skips.json"

    def _load_skips(self) -> None:
        skips: dict[tuple[str, str], dict[str, Any]] = {}
        for agent in AGENT_IDS:
            path = self._skips_path(agent)
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            rows = doc.get("skips", {}) if isinstance(doc, dict) else {}
            if not isinstance(rows, dict):
                continue
            for cid, marker in rows.items():
                if isinstance(marker, dict):
                    skips[(agent, str(cid))] = marker
        with self._lock:
            self._skips = skips
            self._skips_loaded = True

    def _ensure_skips_loaded(self) -> None:
        if not self._skips_loaded:
            self._load_skips()

    def _save_skips_locked(self, agent: str) -> None:
        rows = {cid: marker for (a, cid), marker in self._skips.items()
                if a == agent}
        _atomic_json(self._skips_path(agent), {
            "agent": agent,
            "updatedAt": utc_now(),
            "count": len(rows),
            "skips": rows,
        })

    def _set_skip(self, rec: SessionRecord, reason: str,
                  events: int, scanned: int) -> None:
        self._ensure_skips_loaded()
        with self._lock:
            self._skips[(rec.agent, rec.canonical_id)] = {
                "fingerprint": [list(_fingerprint(p)) for p in rec.parts],
                "reason": reason,
                "events": events,
                "scannedBytes": scanned,
                "at": utc_now(),
            }
            try:
                self._save_skips_locked(rec.agent)
            except OSError:
                pass

    def _clear_skip(self, agent: str, session_id: str) -> None:
        self._ensure_skips_loaded()
        with self._lock:
            if self._skips.pop((agent, session_id), None) is not None:
                try:
                    self._save_skips_locked(agent)
                except OSError:
                    pass

    def _read_search_doc(self, path: Path) -> dict[str, Any] | None:
        """Return cached {body, hasEvents, ...} for one session JSON file."""
        try:
            stat = path.stat()
        except OSError:
            return None
        fingerprint = (stat.st_mtime_ns, stat.st_size)
        key = str(path)
        cached = self._search_doc_cache.get(key)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(doc, dict):
            return None
        events = doc.get("events")
        has_events = isinstance(events, list) and bool(events)
        info = {
            "body": session_body(events) if has_events else "",
            "hasEvents": has_events,
            "fidelity": doc.get("fidelity"),
            "cachedAt": doc.get("cachedAt"),
            "canonicalSessionId": doc.get("canonicalSessionId"),
        }
        self._search_doc_cache[key] = (fingerprint, info)
        return info

    def preload_search_bodies(self, agents: Iterable[str] | None = None) -> int:
        """Load all cached session bodies into this process's cache.

        Called once in each recall worker at pool start; subsequent requests
        only stat files and reuse the parsed body text. Updated files are
        re-read because the cache is keyed by mtime_ns+size.
        """
        wanted = [a for a in (agents if agents is not None else AGENT_IDS) if a in AGENT_IDS]
        loaded = 0
        for agent in wanted:
            directory = self.agent_dir(agent) / "sessions"
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.json")):
                if self._read_search_doc(path) is not None:
                    loaded += 1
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
        for rec in self.index.records_snapshot():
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
        self._prune_skips(grouped, agents=wanted)
        return counts

    def _prune_skips(self, grouped: dict[str, list[dict[str, Any]]],
                     agents: set[str]) -> None:
        self._ensure_skips_loaded()
        for agent in agents:
            live = {r.get("canonicalSessionId") for r in grouped.get(agent, [])}
            with self._lock:
                stale = [key for key in self._skips
                         if key[0] == agent and key[1] not in live]
                for key in stale:
                    self._skips.pop(key, None)
                if stale:
                    try:
                        self._save_skips_locked(agent)
                    except OSError:
                        pass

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
               detected: Iterable[str] | None = None,
               lock_timeout: float = 10.0,
               deadline: float | None = None,
               busy_wait: float = 0.0) -> dict[str, Any]:
        """Bulk writer: refresh the index and re-cache classified bodies.

        Triggered on an agent launch, ``--ingest-now`` or an explicit
        ``POST /v2/database/ingest``. Never called from a read path (reads use
        ``update_on_access`` instead).

        ``deadline`` (epoch seconds) bounds the body-cache phase for the
        bounded bridge-exit ingest: metadata refresh/meta.json still run, and
        anything not reached is left in ``pending``. ``busy_wait`` lets the
        exit path wait briefly for an in-flight writer instead of stealing it.
        """
        signals = sorted(set(detected or []))
        if self._writer_busy and busy_wait > 0:
            wait_until = time.time() + busy_wait
            if deadline is not None:
                wait_until = min(wait_until, deadline)
            while self._writer_busy and time.time() < wait_until:
                time.sleep(0.05)
        with self._lock:
            if self._writer_busy:
                return {"skipped": "ingest_in_progress"}
            self._writer_busy = True
        try:
            cloud_stats: dict[str, Any] | None = None
            # A bounded (exit) ingest must not block on network: it reuses
            # whatever cloud snapshots already exist on disk.
            if self.cloud_sync is not None and deadline is None:
                try:
                    cloud_stats = self.cloud_sync()
                except Exception as error:  # cloud is best-effort; local ingest continues
                    cloud_stats = {
                        "ok": False,
                        "error": f"{type(error).__name__}: {error}",
                        "errorKind": str(getattr(error, "code", "") or type(error).__name__),
                        "at": utc_now(),
                    }
            timeout = min(10.0, max(0.0, lock_timeout))
            if deadline is not None:
                # Phase A (metadata refresh) is still attempted even when the
                # budget is exhausted: _database_write_lock(timeout=0) tries
                # once, and _ingest_locked then skips the body loop.
                timeout = min(timeout, max(0.0, deadline - time.time()))
            try:
                with _database_write_lock(self.root, timeout=timeout):
                    return self._ingest_locked(reason=reason, agents=agents,
                                               force_body=force_body,
                                               signals=signals, cloud=cloud_stats,
                                               deadline=deadline)
            except TimeoutError:
                return {"skipped": "write_locked"}
        finally:
            with self._lock:
                self._writer_busy = False

    def _ingest_locked(self, *, reason: str, agents: Iterable[str] | None,
                       force_body: bool, signals: list[str],
                       cloud: dict[str, Any] | None = None,
                       deadline: float | None = None) -> dict[str, Any]:
        started = time.time()
        wanted = tuple(agents or AGENT_IDS)
        self._ensure_skips_loaded()
        stats = self.index.refresh(agents=wanted)
        counts = self.save_meta()
        cached = 0
        skipped = 0
        still_pending: set[tuple[str, str]] = set()
        timed_out = False
        candidates = [
            rec for rec in self.index.records_snapshot()
            if rec.agent in wanted
            # Cache by fidelity, NOT body_available: a turn-summary agent
            # (TRAE) has no raw messages but its normalised summary events
            # are exactly what a read should return from the database.
            # DSH is included for the text-only search cache (see collector).
            and rec.fidelity not in {"none", "metadata"}
        ]
        for position, rec in enumerate(candidates):
            if deadline is not None and time.time() >= deadline:
                timed_out = True
                # Leave everything not reached in pending for the next ingest.
                for rest in candidates[position:]:
                    rest_path = self.session_path(rest.agent, rest.canonical_id)
                    if (force_body or not rest_path.is_file()
                            or self._cache_stale(rest, rest_path)):
                        still_pending.add((rest.agent, rest.canonical_id))
                break
            key = (rec.agent, rec.canonical_id)
            path = self.session_path(rec.agent, rec.canonical_id)
            if path.is_file() and not force_body and not self._cache_stale(rec, path):
                continue
            fingerprint = [list(_fingerprint(p)) for p in rec.parts]
            marker = self._skips.get(key)
            if (not force_body and marker is not None
                    and marker.get("fingerprint") == fingerprint):
                # Same uncacheable body as last time: do not re-read it.
                skipped += 1
                still_pending.add(key)
                continue
            limit = (self.dsh_cache_max_events if rec.agent == "dsh"
                     else self.cache_max_events)
            if rec.agent == "dsh":
                events, scanned, partial, truncated = collect_dsh_events(
                    rec, self.dsh_scan_cap, limit)
            else:
                events, scanned, partial, truncated = collect_events(rec, self.cache_scan_cap)
            if len(events) > limit or truncated == "scanCap" or partial:
                # Never cache a partial body: a cache hit must not silently
                # look like a complete answer. The live read fallback still
                # serves the full (bounded) source.
                skipped += 1
                still_pending.add(key)
                reason_code = ("events" if len(events) > limit
                               else "scanCap" if truncated == "scanCap" else "partial")
                self._set_skip(rec, reason_code, len(events), scanned)
                continue
            self._clear_skip(rec.agent, rec.canonical_id)
            cache_doc: dict[str, Any] = {
                "agent": rec.agent,
                "canonicalSessionId": rec.canonical_id,
                "fidelity": rec.fidelity,
                "cachedAt": utc_now(),
                "partsFingerprint": fingerprint,
                "scannedBytes": scanned,
                "partialLastLine": partial,
                "truncatedBy": truncated,
                "events": events,
            }
            if rec.agent == "dsh":
                cache_doc["kind"] = "dsh-text-events"
                cache_doc["cacheNote"] = "text-bearing events only (search cache); reads stay on read_driver"
            _atomic_json(path, cache_doc)
            cached += 1
        now = time.time()
        phase = "complete"
        if timed_out:
            phase = "metadata-only" if cached == 0 and skipped == 0 else "partial"
        search_index_stats: dict[str, Any] | None = None
        try:
            search_index_stats = sync_search_index(
                self.root, acquire_lock=False, deadline=deadline)
        except Exception as error:  # derived index is best-effort
            search_index_stats = {"error": f"{type(error).__name__}: {error}"}
        self.last_ingest_at = now
        self.ingest_count += 1
        if reason == "bridge-exit":
            self.last_exit_ingest_at = utc_now()
        manifest = {
            "version": VERSION,
            "database": str(self.root),
            "classification": "by-agent-directory",
            "agents": counts,
            "totalRecords": sum(counts.values()),
            "bodyCachePolicy": "ndjson-and-dsh-text-events",
            "cacheMaxEvents": self.cache_max_events,
            "dshCacheMaxEvents": self.dsh_cache_max_events,
            "staleAfterSec": self.stale_after,
            "trigger": dict(self.trigger_config),
            "lastIngestAt": utc_now(),
            "lastExitIngestAt": self.last_exit_ingest_at,
            "ingestCount": self.ingest_count,
            "lastStats": {**stats, "bodyCached": cached, "bodySkipped": skipped,
                          "reason": reason, "detected": signals, "phase": phase,
                          **({"searchIndex": search_index_stats}
                             if search_index_stats is not None else {})},
            "tombstones": [
                {"agent": a, "canonicalId": c}
                for a, c in sorted(self.index.tombstones_snapshot())
            ],
        }
        if cloud is not None:
            manifest["lastStats"]["cloud"] = cloud
            manifest["lastCloudSync"] = {**cloud, "at": utc_now()}
        _atomic_json(self.manifest_path, manifest)
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "at": utc_now(), "reason": reason, "durationMs": round((now - started) * 1000, 1),
                "refresh": stats, "bodyCached": cached, "bodySkipped": skipped,
                "agents": counts, "detected": signals, "phase": phase,
                **({"cloud": cloud} if cloud is not None else {}),
            }, ensure_ascii=False) + "\n")
        with self._lock:
            # Bodies skipped again stay pending (status.pending reflects that
            # they are still uncached); pending keys for agents not touched by
            # this ingest are preserved.
            self._pending = {k for k in self._pending if k[0] not in wanted} | still_pending
            self._dirty = False
        result = {**stats, "bodyCached": cached, "bodySkipped": skipped,
                  "agents": counts, "reason": reason, "detected": signals,
                  "phase": phase}
        if search_index_stats is not None:
            result["searchIndex"] = search_index_stats
        if cloud is not None:
            result["cloud"] = cloud
        return result

    def _cache_stale(self, rec: SessionRecord, path: Path) -> bool:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        return doc.get("partsFingerprint") != [list(_fingerprint(p)) for p in rec.parts]

    def _log(self, row: dict[str, Any]) -> None:
        try:
            rotate_log_if_needed(self.log_path, self.log_max_bytes)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _log_watch(self, row: dict[str, Any]) -> None:
        """Watcher lifecycle events go to their own log, not ingest-log."""
        try:
            rotate_log_if_needed(self.watch_log_path, self.log_max_bytes)
            with self.watch_log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def note_process_exit(self, reason: str, *, skipped: bool = False) -> None:
        """Record why the process exited (bridge-exit / no-agent-exit / idle-exit).

        ``skipped`` means the bounded final ingest did not run (for example
        ``--exit-ingest-timeout 0``); in that case the legacy
        ``lastExitIngestAt`` semantics are left untouched and only the new
        process-level fields are written.
        """
        self.last_exit_reason = reason
        self.last_exit_ingest_skipped = skipped
        fields: dict[str, Any] = {"lastExitReason": reason, "lastExitIngestSkipped": skipped}
        if not skipped:
            self.last_process_exit_ingest_at = utc_now()
            fields["lastProcessExitIngestAt"] = self.last_process_exit_ingest_at
        self._touch_manifest(**fields)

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
            if agent != "dsh":
                reason_code = ("events" if len(events) > self.cache_max_events
                               else "scanCap" if truncated == "scanCap" else "partial")
                self._set_skip(rec, reason_code, len(events), scanned)
            return False
        with self._lock:
            if self._writer_busy:
                self._pending.add(key)
                self._dirty = True
                return False
            self._writer_busy = True
        try:
            try:
                with _database_write_lock(self.root):
                    self._ensure_skips_loaded()
                    stats = self.index.refresh(agents=[agent])
                    self.save_meta(agents=[agent])
                    _atomic_json(self.session_path(agent, rec.canonical_id), {
                        "agent": agent,
                        "canonicalSessionId": rec.canonical_id,
                        "fidelity": rec.fidelity,
                        "cachedAt": utc_now(),
                        "cachedBy": "on-access",
                        # Fingerprint of the parts the events were actually
                        # read from. Using a newer refresh snapshot here would
                        # pair new fingerprints with old events and make the
                        # stale cache look fresh forever.
                        "partsFingerprint": [list(_fingerprint(p)) for p in rec.parts],
                        "scannedBytes": scanned,
                        "partialLastLine": partial,
                        "truncatedBy": truncated,
                        "events": events,
                    })
                    try:
                        sync_search_index(self.root, only=[(agent, rec.canonical_id)],
                                          acquire_lock=False)
                    except Exception:  # derived index is best-effort
                        pass
                    self._clear_skip(agent, rec.canonical_id)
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
            except TimeoutError:
                with self._lock:
                    self._pending.add(key)
                    self._dirty = True
                return False
        finally:
            with self._lock:
                self._writer_busy = False

    def refresh_agent(self, agent: str) -> dict[str, Any] | None:
        """Refresh one agent on an access miss (e.g. a brand-new session).

        Shares the single-writer gate and the cross-process lock with
        ``ingest``/``update_on_access``; returns None when another writer is
        busy (the caller falls back to whatever the index already has).
        """
        if agent not in AGENT_IDS:
            return None
        with self._lock:
            if self._writer_busy:
                return None
            self._writer_busy = True
        try:
            try:
                with _database_write_lock(self.root):
                    self._ensure_skips_loaded()
                    stats = self.index.refresh(agents=[agent])
                    self.save_meta(agents=[agent])
                    return stats
            except TimeoutError:
                return None
        finally:
            with self._lock:
                self._writer_busy = False

    # ---- observability ------------------------------------------------------

    def _last_ingest_epoch(self) -> float:
        """Last ingest time (in-memory, falling back to manifest.json)."""
        if self.last_ingest_at:
            return self.last_ingest_at
        try:
            doc = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            stamp = doc.get("lastIngestAt") if isinstance(doc, dict) else None
            if isinstance(stamp, str):
                return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except (OSError, ValueError):
            pass
        return 0.0

    def staleness(self) -> dict[str, Any]:
        """Freshness of the database; drives the on-demand "stale" hint."""
        now = time.time()
        last_epoch = self._last_ingest_epoch()
        age = round(max(0.0, now - last_epoch), 1) if last_epoch else None
        stale = True if age is None else age > self.stale_after
        if age is None:
            hint = "no ingest recorded yet; run --ingest-now (on-demand)"
        elif stale:
            hint = (f"database is {age / 3600:.1f}h old (limit "
                    f"{self.stale_after / 3600:.1f}h); refresh on demand with --ingest-now")
        else:
            hint = "fresh"
        last_iso = (datetime.fromtimestamp(last_epoch, timezone.utc
                                           ).isoformat().replace("+00:00", "Z")
                    if last_epoch else None)
        return {
            "stale": stale,
            "lastIngestAt": last_iso,
            "lastIngestAgeSec": age,
            "staleAfterSec": self.stale_after,
            "staleHint": hint,
        }

    def search_bodies(self, query: str, *, agents: Iterable[str] | None = None,
                      limit: int = 20, backend: str = "auto") -> dict[str, Any]:
        """Full-text search over cached session bodies (messages and summaries).

        Only sessions whose bodies are cached are searched (DSH text events,
        NDJSON agents, Trae cloud/summary snapshots). Metadata-only or
        uncached sessions are counted in ``sessionsWithoutBody`` rather than
        silently returning wrong results.
        """
        q = (query or "").strip()
        terms = [t for t in q.lower().split() if t]
        # Repeated query terms are common in long pasted prompts. Counting the
        # same term 100+ times per candidate dominated recall latency (D05);
        # compute the legacy fields on unique terms but keep the old weighted
        # sum over the original term list so scores stay compatible.
        unique_terms = list(dict.fromkeys(terms))
        tokens = tokenize_query(q)
        wanted = [a for a in (agents if agents is not None else AGENT_IDS) if a in AGENT_IDS]
        cap = max(1, min(int(limit or 20), 100))
        meta: dict[tuple[str, str], SessionRecord] = {}
        if self.index is not None:
            meta = {(r.agent, r.canonical_id): r for r in self.index.records_snapshot()}
        results: list[dict[str, Any]] = []
        scanned = 0
        without_body = 0
        search_backend = "json-scan"
        search_degraded = False
        if terms:
            documents: list[dict[str, Any]] = []
            used_index = False
            if backend != "json" and tokens:
                # Use the full candidate budget. If even that caps the BM25
                # list, fall through to the JSON scan: reranking a partial
                # pool would silently disagree with the JSON backend.
                index_result = search_candidates(self.root, q, limit=CANDIDATE_LIMIT)
                if index_result is None:
                    search_degraded = backend == "index"
                elif index_result.get("truncated"):
                    # Partial FTS candidate list: correctness first. Forced
                    # index mode reports the fallback as degraded; auto mode
                    # simply reports searchBackend=json-scan.
                    search_degraded = backend == "index"
                else:
                    candidates = [item for item in index_result.get("candidates", [])
                                  if item.get("agent") in wanted]
                    used_index = True
                    search_backend = "sqlite-fts5"
                    index_meta = index_result.get("meta", {})
                    if agents is not None:
                        scanned = sum(int(index_meta.get(f"agent:{agent}:scanned", 0) or 0)
                                      for agent in wanted)
                        without_body = sum(
                            int(index_meta.get(f"agent:{agent}:withoutBody", 0) or 0)
                            for agent in wanted)
                    else:
                        scanned = int(index_meta.get("scannedSessions", 0) or 0)
                        without_body = int(index_meta.get("sessionsWithoutBody", 0) or 0)
                    for candidate in candidates:
                        agent = str(candidate["agent"])
                        session_id = str(candidate["sessionId"])
                        path = self.agent_dir(agent) / "sessions" / f"{session_id}.json"
                        info = self._read_search_doc(path)
                        if info is None:
                            continue
                        body = info.get("body") or ""
                        if not body:
                            continue
                        rec = meta.get((agent, session_id))
                        # Fresh in-memory meta wins over the index's copy:
                        # the FTS row is only rewritten when the body file
                        # changes, so title/updatedAt there can lag behind
                        # meta.json and would skew time decay versus the
                        # JSON backend. Candidate values are the fallback
                        # when the record is not loaded.
                        title = ((rec.title if rec is not None else None)
                                 or candidate.get("title") or "")
                        workspace = ((rec.workspace if rec is not None else None)
                                     or candidate.get("workspace") or "")
                        documents.append({
                            "key": (agent, session_id),
                            "agent": agent,
                            "sessionId": session_id,
                            "body": body,
                            "title": title,
                            "workspace": workspace,
                            "fidelity": info.get("fidelity"),
                            "cachedAt": info.get("cachedAt"),
                            "updatedAt": ((rec.updated_at if rec is not None else None)
                                          or candidate.get("updatedAt")
                                          or info.get("cachedAt")),
                        })
            if not used_index:
                for agent in wanted:
                    directory = self.agent_dir(agent) / "sessions"
                    if not directory.is_dir():
                        continue
                    for path in sorted(directory.glob("*.json")):
                        info = self._read_search_doc(path)
                        if info is None:
                            continue
                        if not info.get("hasEvents"):
                            without_body += 1
                            continue
                        scanned += 1
                        session_id = str(info.get("canonicalSessionId") or path.stem)
                        rec = meta.get((agent, session_id))
                        title = (rec.title if rec is not None else None) or ""
                        workspace = (rec.workspace if rec is not None else None) or ""
                        body = info.get("body") or ""
                        documents.append({
                            "key": (agent, session_id),
                            "agent": agent,
                            "sessionId": session_id,
                            "body": body,
                            "title": title,
                            "workspace": workspace,
                            "fidelity": info.get("fidelity"),
                            "cachedAt": info.get("cachedAt"),
                            "updatedAt": ((rec.updated_at if rec is not None else None)
                                          or info.get("cachedAt")),
                        })
            global_df: dict[str, int] | None = None
            corpus_size: int | None = None
            if used_index:
                try:
                    freq = token_document_frequency(self.root, tokens)
                except Exception:
                    freq = None
                if freq:
                    global_df = {str(k): int(v) for k, v in (freq.get("df") or {}).items()}
                    corpus_size = int(freq.get("documents") or 0) or None
            for row in rank_documents(
                    q, documents, token_df=global_df, corpus_size=corpus_size)[:cap]:
                item = row["doc"]
                body = item["body"]
                low = body.lower()
                title = item["title"]
                workspace = item["workspace"]
                low_meta = (title + "\n" + workspace).lower()
                # Legacy fields keep their pre-RRF semantics for compatibility.
                counts = {term: low.count(term) for term in unique_terms}
                title_hits = {term: low_meta.count(term) for term in unique_terms}
                legacy_score = (sum(counts[term] for term in terms)
                                + 10 * sum(title_hits[term] for term in terms))
                snippets: list[str] = []
                seen_snippets: set[str] = set()
                for token in [*tokens, *unique_terms]:
                    pos = low.find(token)
                    if pos < 0:
                        continue
                    start = max(0, pos - 70)
                    end = min(len(body), pos + len(token) + 70)
                    snippet = re.sub(r"\s+", " ", body[start:end]).strip()
                    if snippet and snippet not in seen_snippets:
                        seen_snippets.add(snippet)
                        snippets.append(snippet)
                    if len(snippets) >= 4:
                        break
                results.append({
                    "agent": item["agent"],
                    "sessionId": item["sessionId"],
                    "canonicalSessionId": item["sessionId"],
                    "title": title or None,
                    "workspace": workspace or None,
                    "fidelity": item["fidelity"],
                    "cachedAt": item["cachedAt"],
                    "updatedAt": item["updatedAt"],
                    "score": legacy_score,
                    "matches": {t: counts[t] + title_hits[t] for t in unique_terms},
                    "snippets": snippets[:4],
                    "rankScore": row["rankScore"],
                    "matchedTokens": row.get("matchedTokens", []),
                    "informativeMatchedTokens": row.get("informativeMatchedTokens", []),
                    "queryTokenCount": row.get("queryTokenCount", len(tokens)),
                    "channels": row["channels"],
                    "ranking": row["ranking"],
                })
        return {
            "query": q,
            "terms": terms,
            "queryTokens": tokens,
            "searchVersion": SEARCH_VERSION,
            "searchBackend": search_backend,
            "searchDegraded": search_degraded,
            "agents": wanted,
            "scannedSessions": scanned,
            "sessionsWithoutBody": without_body,
            "returned": len(results),
            "results": results,
        }

    def status(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        cached: dict[str, int] = {}
        for agent in AGENT_IDS:
            path = self.meta_path(agent)
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                counts[agent] = int(doc.get("count", 0))
            except (OSError, ValueError):
                counts[agent] = 0
            sessions_dir = self.agent_dir(agent) / "sessions"
            cached[agent] = (sum(1 for _ in sessions_dir.glob("*.json"))
                             if sessions_dir.is_dir() else 0)
        body_files = sum(cached.values())
        now = time.time()
        last_epoch = self._last_ingest_epoch()
        last_iso = (datetime.fromtimestamp(last_epoch, timezone.utc
                                           ).isoformat().replace("+00:00", "Z")
                    if last_epoch else None)
        age = round(max(0.0, now - last_epoch), 1) if last_epoch else None
        stale = True if age is None else age > self.stale_after
        if age is None:
            stale_hint = "no ingest recorded yet; run --ingest-now (on-demand)"
        elif stale:
            stale_hint = (f"database is {age / 3600:.1f}h old (limit "
                          f"{self.stale_after / 3600:.1f}h); refresh on demand with --ingest-now")
        else:
            stale_hint = "fresh"
        manifest: dict[str, Any] = {}
        try:
            loaded = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except (OSError, ValueError):
            pass
        return {
            "root": str(self.root),
            "version": VERSION,
            "classification": "by-agent-directory",
            "agents": counts,
            "agentsDetail": {a: {"records": counts.get(a, 0), "cachedBodies": cached.get(a, 0)}
                             for a in AGENT_IDS},
            "totalRecords": sum(counts.values()),
            "bodyCacheFiles": body_files,
            "pending": self.pending_count(),
            "skipMarkers": len(self._skips),
            "lastIngestAt": last_iso,
            "lastIngestAgeSec": age,
            "stale": stale,
            "staleAfterSec": self.stale_after,
            "staleHint": stale_hint,
            "ingestCount": self.ingest_count,
            "trigger": dict(self.trigger_config),
            "launchWatch": self.launch_watch,
            "lastExitIngestAt": self.last_exit_ingest_at,
            "lastProcessExitIngestAt": self.last_process_exit_ingest_at,
            "lastExitReason": self.last_exit_reason,
            "lastExitIngestSkipped": self.last_exit_ingest_skipped,
            "lastCloudSync": manifest.get("lastCloudSync"),
            "logBytes": {
                "ingest": self.log_path.stat().st_size if self.log_path.is_file() else 0,
                "watch": self.watch_log_path.stat().st_size if self.watch_log_path.is_file() else 0,
            },
            "searchIndex": search_index_status(self.root),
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
        self._lifecycle_lock = threading.RLock()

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
        must still be seen as a launch. Pending bodies (uncacheable sessions)
        do not keep the thread alive: the next agent launch triggers ingest
        again anyway.
        """
        now = time.time() if now is None else now
        with self._lifecycle_lock:
            if self._rearmed_at and now - self._rearmed_at < self.rearm_grace:
                return False
            return (not self._active and not self._deferred
                    and not any(self._pids.values()))

    def check(self, now: float | None = None) -> dict[str, Any] | None:
        """One watcher tick; returns the last ingest stats or None."""
        now = time.time() if now is None else now
        launched, exited = self.detect()
        if launched:
            with self._lifecycle_lock:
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
                self.db._log_watch({"at": utc_now(), "reason": "launch_watch_error",
                                    "error": str(error)})
            if self.should_finish():
                break
        stopped_by_user = self._stop.is_set()
        # Flip the lifecycle state atomically so an HTTP re-arm can never
        # interleave between "_finished = True" and the status update.
        with self._lifecycle_lock:
            self._finished = True
            self.db.launch_watch = "stopped" if stopped_by_user else "stopped-no-agents"
        if not stopped_by_user:
            self.db._log_watch({"at": utc_now(), "reason": "launch_watch_stopped",
                                "cause": "no-agent-processes"})

    def start(self) -> threading.Thread:
        with self._lifecycle_lock:
            self._finished = False
            self.db.launch_watch = "running"
            self._thread = threading.Thread(target=self._loop, name="bridge-agent-launch",
                                            daemon=True)
            self._thread.start()
            return self._thread

    def ensure_running(self) -> bool:
        """Lazy re-arm after a natural stop (called on HTTP activity)."""
        with self._lifecycle_lock:
            if self._stop.is_set():
                return False
            alive = self._thread is not None and self._thread.is_alive()
            if alive and not self._finished:
                return False
            self._rearmed_at = time.time()
            self.start()
            self.db._log_watch({"at": utc_now(), "reason": "launch_watch_rearmed",
                                "cause": "http-activity"})
            return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            # The watcher thread is a daemon sleeping on _stop.wait(tick); no
            # need to wait a whole tick during a bounded exit.
            self._thread.join(timeout=0.2)


def default_database_root() -> Path:
    """``<bridge container>/database`` (sibling of repo/ and tools/)."""
    return Path(__file__).resolve().parents[2] / "database"


__all__ = [
    "LocalDatabase", "AgentLaunchWatcher", "normalise_event", "collect_events",
    "agent_pids", "agent_root_stamps", "process_snapshot",
    "default_database_root", "AGENT_PROCESS_HINTS", "AGENT_ROOT_HINTS",
    "DEFAULT_MIN_INTERVAL", "DEFAULT_TICK", "DEFAULT_REARM_GRACE",
    "DEFAULT_CACHE_MAX_EVENTS", "DEFAULT_DSH_CACHE_MAX_EVENTS",
    "DEFAULT_DSH_SCAN_CAP", "DEFAULT_STALE_AFTER", "DEFAULT_LOG_MAX_BYTES",
    "rotate_log_if_needed", "collect_dsh_events",
]
