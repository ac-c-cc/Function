#!/usr/bin/env python3
"""Read driver: turn a DSH session log into bounded, read-only events.

Why this file exists
--------------------
`submit_driver.py` owns delivery (prompt -> dsh-tui inject channel). This
module owns the opposite direction: reading what a session already contains.
The bridge v1 index only knows *metadata* (title/cwd/state); the durable
conversation is in `~/.dsh/sessions/<slug>/<id>/session.v4.jsonl.zstd`.

Concrete layout verified on 2026-12-13 against 29 real logs
------------------------------------------------------------
* `session.v4.jsonl.zstd` is a **concatenation of zstd frames**. A frame does
  NOT map 1:1 to an NDJSON event (measured: 210 frames / 440 events in one log;
  3970 frames / seq 7098 in a larger log). `decompress()` only returns the
  first frame; `stream_reader()` returns the whole stream.
* Event shape: `{"type": ..., "seq": ..., "time": ..., "data": {...}}`.
  Message events carry text in
    - `user/message`:      `data.content[]`
    - `assistant/message`: `data.message.content[]`
  where each content part is `{"type": "text"|"reasoning"|..., "text": "..."}`.
* Deleted sessions live in `~/.dsh/trash/<id>-<timestamp>/<slug>/<id>/`;
  they are NOT in the bridge's `sessions()` index.

Frame index
-----------
A derived frame index (offset/compressed length/decompressed length, line
boundary flag, per-frame event-type histogram) is cached in the bridge root
(never in the session directory) and invalidated by path/size/mtime. Summary
reads need no decompression; event/message windows only decompress the frames
covering the requested matched-event range (tail reads only touch tail
frames). The index stores counts and timestamps only, never event text.

Safety model
------------
Read-only. Never writes to a session directory, never decompresses beyond a
fixed ceiling, never returns more than `maxBytes` of text, and never puts event
text into the audit journal. The HTTP bearer token still gates the request.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import threading
from collections import Counter
from pathlib import Path
from typing import Any

try:
    import zstandard as _zstd  # type: ignore  # optional: zstd frame streams
except ImportError:  # pragma: no cover - exercised when dependency absent
    _zstd = None

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
LOG_NAME_RE = re.compile(r"^session\..*\.jsonl")

MESSAGE_TYPES = {"user/message", "assistant/message"}
SCOPES = {"messages", "events", "summary"}
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
DEFAULT_MAX_BYTES = 262_144          # 256 KiB of returned text
MAX_MAX_BYTES = 2 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 128 * 1024 * 1024
READ_CHUNK = 1024 * 1024
FRAME_CACHE_VERSION = 1
FRAME_CACHE_MAX_ENTRIES = 32

_FRAME_CACHE: dict[str, dict[str, Any]] = {}
_FRAME_CACHE_LOCK = threading.Lock()
# One build lock per log path: simultaneous read requests on a growing session
# must not each decompress the whole file to build the same frame index.
_FRAME_BUILD_LOCKS: dict[str, threading.Lock] = {}
_FRAME_BUILD_LOCKS_GUARD = threading.Lock()


def _frame_build_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _FRAME_BUILD_LOCKS_GUARD:
        lock = _FRAME_BUILD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FRAME_BUILD_LOCKS[key] = lock
        return lock


class ReadError(Exception):
    """A read failure that carries the bridge error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def id_variants(session_id: str) -> list[str]:
    """DSH stores both `<uuid>` and `session-<uuid>` spellings."""
    variants = [session_id]
    if session_id.lower().startswith("session-"):
        variants.append(session_id[8:])
    else:
        variants.append(f"session-{session_id}")
    return variants


def _decompress(path: Path) -> tuple[str, int, int, str]:
    """Return (text, compressedBytes, decompressedBytes, encoding)."""
    raw = path.read_bytes()
    if raw[:4] != ZSTD_MAGIC:
        return raw.decode("utf-8", errors="ignore"), len(raw), len(raw), "jsonl"
    if _zstd is None:
        raise ReadError("zstd_unavailable",
                        "zstandard is not installed; cannot read compressed session log")
    decompressor = _zstd.ZstdDecompressor()
    chunks: list[bytes] = []
    total = 0
    with decompressor.stream_reader(io.BytesIO(raw)) as reader:
        while True:
            chunk = reader.read(READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_DECOMPRESSED_BYTES:
                raise ReadError("log_too_large",
                                f"decompressed log exceeds {MAX_DECOMPRESSED_BYTES} bytes")
            chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="ignore"), len(raw), total, "zstd-frames"


# ---- frame index ------------------------------------------------------------

def _frame_cache_key(path: Path, stat: os.stat_result) -> str:
    return f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}"


def _frame_cache_file(cache_dir: Path, key: str) -> Path:
    return Path(cache_dir) / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:24] + ".json")


def _remember_frame_index(key: str, index: dict[str, Any]) -> None:
    with _FRAME_CACHE_LOCK:
        _FRAME_CACHE[key] = index
        while len(_FRAME_CACHE) > FRAME_CACHE_MAX_ENTRIES:
            _FRAME_CACHE.pop(next(iter(_FRAME_CACHE)))


def _load_frame_index(path: Path, stat: os.stat_result,
                      cache_dir: Path | None = None) -> tuple[dict[str, Any] | None, bool]:
    """Return (index, fromCache). Cache file only stores offsets/counts."""
    key = _frame_cache_key(path, stat)
    with _FRAME_CACHE_LOCK:
        cached = _FRAME_CACHE.get(key)
    if cached is not None:
        return cached, True
    if cache_dir is not None:
        cache_file = _frame_cache_file(cache_dir, key)
        try:
            doc = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        if (isinstance(doc, dict) and doc.get("version") == FRAME_CACHE_VERSION
                and doc.get("path") == str(path)
                and doc.get("size") == stat.st_size
                and doc.get("mtimeNs") == stat.st_mtime_ns
                and isinstance(doc.get("frames"), list)):
            _remember_frame_index(key, doc)
            return doc, True
    return None, False


def _save_frame_index(path: Path, stat: os.stat_result, index: dict[str, Any],
                      cache_dir: Path | None = None) -> None:
    key = _frame_cache_key(path, stat)
    _remember_frame_index(key, index)
    if cache_dir is None:
        return
    try:
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        target = _frame_cache_file(Path(cache_dir), key)
        temp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        temp.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8")
        os.replace(temp, target)
    except OSError:
        pass


def _consume_lines(payload: bytes) -> tuple[list[Any], bytes]:
    """Split complete lines from ``payload``; return (events, remainder)."""
    events: list[Any] = []
    lines = payload.split(b"\n")
    remainder = lines.pop()
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            events.append(None)
            continue
        events.append(event)
    return events, remainder


def _build_frame_index(path: Path, raw: bytes, stat: os.stat_result) -> dict[str, Any]:
    """Decompress every frame once and store offsets/counts (no text)."""
    if _zstd is None:
        raise ReadError("zstd_unavailable",
                        "zstandard is not installed; cannot read compressed session log")
    decompressor = _zstd.ZstdDecompressor()
    view = memoryview(raw)
    offset = 0
    total_out = 0
    total_events = 0
    bad_lines = 0
    histogram: Counter[str] = Counter()
    first_time: int | None = None
    last_time: int | None = None
    frames: list[dict[str, Any]] = []
    pending = b""
    while offset < len(raw):
        obj = decompressor.decompressobj()
        try:
            output = obj.decompress(view[offset:])
        except Exception as error:  # zstd frame error
            raise ReadError("read_error", f"could not decompress zstd frame: {error}") from error
        if not obj.eof:
            raise ReadError("read_error", "zstd frame did not terminate cleanly")
        chunk = view[offset:]
        used = len(chunk) - len(obj.unused_data)
        if used <= 0:
            raise ReadError("read_error", "zstd frame made no progress")
        total_out += len(output)
        if total_out > MAX_DECOMPRESSED_BYTES:
            raise ReadError("log_too_large",
                            f"decompressed log exceeds {MAX_DECOMPRESSED_BYTES} bytes")
        clean_start = pending == b""
        pending += output
        frame_events, pending = _consume_lines(pending)
        frame_types: Counter[str] = Counter()
        for event in frame_events:
            if not isinstance(event, dict):
                bad_lines += 1
                continue
            event_type = str(event.get("type", "?"))
            frame_types[event_type] += 1
            histogram[event_type] += 1
            total_events += 1
            timestamp = event.get("time")
            if isinstance(timestamp, int):
                first_time = timestamp if first_time is None else min(first_time, timestamp)
                last_time = timestamp if last_time is None else max(last_time, timestamp)
        frames.append({
            "off": offset,
            "comp": used,
            "out": len(output),
            "clean": clean_start,
            "events": sum(frame_types.values()),
            "types": dict(frame_types),
        })
        offset += used
    if pending.strip():
        # A final line without trailing newline is parsed like splitlines().
        try:
            event = json.loads(pending)
        except ValueError:
            event = None
        if isinstance(event, dict):
            event_type = str(event.get("type", "?"))
            histogram[event_type] += 1
            total_events += 1
            timestamp = event.get("time")
            if isinstance(timestamp, int):
                first_time = timestamp if first_time is None else min(first_time, timestamp)
                last_time = timestamp if last_time is None else max(last_time, timestamp)
            if frames:
                frames[-1]["events"] += 1
                types = frames[-1]["types"]
                types[event_type] = types.get(event_type, 0) + 1
            else:
                frames.append({"off": 0, "comp": len(raw), "out": len(pending),
                               "clean": True, "events": 1, "types": {event_type: 1}})
        else:
            bad_lines += 1
    return {
        "version": FRAME_CACHE_VERSION,
        "path": str(path),
        "size": stat.st_size,
        "mtimeNs": stat.st_mtime_ns,
        "encoding": "zstd-frames",
        "compressedBytes": len(raw),
        "decompressedBytes": total_out,
        "totalEvents": total_events,
        "badLines": bad_lines,
        "typeHistogram": dict(histogram.most_common()),
        "firstTime": first_time,
        "lastTime": last_time,
        "frames": frames,
    }


def _frame_matched_count(frame: dict[str, Any], wanted_types: set[str] | None) -> int:
    types = frame.get("types") or {}
    if wanted_types is None:
        return sum(int(value) for value in types.values())
    return sum(int(types.get(event_type, 0)) for event_type in wanted_types)


def _total_matched(index: dict[str, Any], wanted_types: set[str] | None) -> int:
    if wanted_types is None:
        return int(index.get("totalEvents", 0))
    histogram = index.get("typeHistogram") or {}
    return sum(int(histogram.get(event_type, 0)) for event_type in wanted_types)


def _content_parts(event: dict[str, Any]) -> list[Any]:
    data = event.get("data")
    if not isinstance(data, dict):
        return []
    parts = data.get("content")
    if not isinstance(parts, list):
        message = data.get("message")
        parts = message.get("content") if isinstance(message, dict) else None
    return parts if isinstance(parts, list) else []


def extract_text(event: dict[str, Any], *, include_reasoning: bool = False) -> str | None:
    """Best-effort human text from a message event; None for non-text events."""
    parts = _content_parts(event)
    if not parts:
        return None
    allowed = {"text", "reasoning"} if include_reasoning else {"text"}
    texts = [part.get("text") for part in parts
             if isinstance(part, dict) and part.get("type") in allowed
             and isinstance(part.get("text"), str)]
    return "\n".join(texts) if texts else None


def compact_event(event: dict[str, Any], *, include_reasoning: bool = False) -> dict[str, Any]:
    row: dict[str, Any] = {
        "seq": event.get("seq"),
        "type": event.get("type"),
        "time": event.get("time"),
    }
    data = event.get("data")
    if isinstance(data, dict):
        for key in ("turn", "step", "role", "id"):
            if key in data:
                row[key] = data[key]
        message = data.get("message")
        if isinstance(message, dict):
            for key in ("turn", "step", "role", "id"):
                if key in message and key not in row:
                    row[key] = message[key]
        # DSH stores synthetic user-role context (runtime-context, time-context,
        # skill catalog, compact checkpoints, ...) as user/message events. Keep
        # the source kind so recall can tell those apart from real user turns
        # without relying on brittle text prefixes.
        source = data.get("source")
        if isinstance(source, dict) and isinstance(source.get("kind"), str):
            row["sourceKind"] = source["kind"]
    text = extract_text(event, include_reasoning=include_reasoning)
    if text is not None:
        row["text"] = text
    return row


def find_log(dsh_home: Path, session_id: str, *, include_trash: bool = False) -> tuple[Path, str] | None:
    """Locate the log for an exact session id. Never route by cwd/title."""
    wanted = set(id_variants(session_id))
    roots: list[tuple[Path, str]] = [(dsh_home / "sessions", "active")]
    if include_trash:
        roots.append((dsh_home / "trash", "trash"))
    for root, location in roots:
        if not root.is_dir():
            continue
        if location == "active":
            for slug_dir in sorted(root.iterdir()):
                if not slug_dir.is_dir():
                    continue
                for name in wanted:
                    candidate = slug_dir / name
                    if candidate.is_dir():
                        logs = sorted(p for p in candidate.iterdir()
                                     if p.is_file() and LOG_NAME_RE.match(p.name))
                        if logs:
                            return logs[0], location
        else:
            for entry in sorted(root.iterdir()):
                if not entry.is_dir() or not any(w in entry.name for w in wanted):
                    continue
                logs = sorted(p for p in entry.rglob("*")
                             if p.is_file() and LOG_NAME_RE.match(p.name))
                if logs:
                    return logs[0], location
    return None


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def read_session_log(
    dsh_home: Path,
    session_id: str,
    *,
    scope: str = "messages",
    types: Any = None,
    limit: Any = DEFAULT_LIMIT,
    offset: Any = 0,
    max_bytes: Any = DEFAULT_MAX_BYTES,
    include_reasoning: bool = False,
    include_trash: bool = False,
    cache_dir: Path | None = None,
    tail: bool = False,
) -> dict[str, Any]:
    """Read bounded events from one session log. Pure read; raises ReadError.

    ``tail=True`` selects the last ``limit`` matched events of the snapshot
    (instead of an explicit offset), so callers that only need the recent
    conversation tail do not have to issue a summary read first.
    """
    if scope not in SCOPES:
        raise ReadError("bad_request", f"scope must be one of {sorted(SCOPES)}")
    wanted_types: set[str] | None = None
    if isinstance(types, list) and types:
        wanted_types = {str(item) for item in types}
    elif scope == "messages":
        wanted_types = set(MESSAGE_TYPES)

    cap = _clamp_int(limit, DEFAULT_LIMIT, 1, MAX_LIMIT)
    start = 0 if tail else _clamp_int(offset, 0, 0, 10_000_000)
    byte_cap = _clamp_int(max_bytes, DEFAULT_MAX_BYTES, 1, MAX_MAX_BYTES)

    found = find_log(dsh_home, session_id, include_trash=include_trash)
    if found is None:
        hint = "" if include_trash else " (try includeTrash=true for deleted sessions)"
        raise ReadError("no_session_log", "no session log for this id" + hint)
    path, location = found
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
        stat = path.stat()
    except OSError as error:
        raise ReadError("read_error", f"could not read session log: {error}") from error

    frame_index: dict[str, Any] | None = None
    index_cached = False
    frames_decompressed = 0
    jsonl_events: list[dict[str, Any]] | None = None
    if magic == ZSTD_MAGIC:
        if _zstd is None:
            raise ReadError("zstd_unavailable",
                            "zstandard is not installed; cannot read compressed session log")
        try:
            frame_index, index_cached = _load_frame_index(path, stat, cache_dir)
            if frame_index is None:
                with _frame_build_lock(path):
                    # Re-stat under the path lock: another thread may have
                    # built the index while this one was waiting, and the log
                    # may also have grown during the wait.
                    try:
                        current_stat = path.stat()
                    except OSError:
                        current_stat = stat
                    frame_index, index_cached = _load_frame_index(
                        path, current_stat, cache_dir)
                    if frame_index is None:
                        raw = path.read_bytes()
                        frame_index = _build_frame_index(path, raw, current_stat)
                        _save_frame_index(path, current_stat, frame_index, cache_dir)
                    stat = current_stat
        except ReadError:
            raise
        except Exception as error:
            raise ReadError("read_error", f"could not read session log: {error}") from error
        encoding = "zstd-frames"
        compressed = int(frame_index["compressedBytes"])
        decompressed = int(frame_index["decompressedBytes"])
        histogram = Counter(frame_index.get("typeHistogram") or {})
        bad_lines = int(frame_index.get("badLines", 0))
        total_events = int(frame_index.get("totalEvents", 0))
        first_time = frame_index.get("firstTime")
        last_time = frame_index.get("lastTime")
        total_matched = _total_matched(frame_index, wanted_types)
    else:
        try:
            text, compressed, decompressed, encoding = _decompress(path)
        except ReadError:
            raise
        except (OSError, ValueError) as error:
            raise ReadError("read_error", f"could not read session log: {error}") from error
        jsonl_events = []
        histogram = Counter()
        bad_lines = 0
        first_time = None
        last_time = None
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                bad_lines += 1
                continue
            if not isinstance(event, dict):
                bad_lines += 1
                continue
            event_type = str(event.get("type", "?"))
            histogram[event_type] += 1
            timestamp = event.get("time")
            if isinstance(timestamp, int):
                first_time = timestamp if first_time is None else min(first_time, timestamp)
                last_time = timestamp if last_time is None else max(last_time, timestamp)
            jsonl_events.append(event)
        total_events = len(jsonl_events)
        matched = [event for event in jsonl_events
                   if wanted_types is None or str(event.get("type", "?")) in wanted_types]
        total_matched = len(matched)

    if tail:
        start = max(0, total_matched - cap)
    result: dict[str, Any] = {
        "sessionId": session_id,
        "source": "filesystem",
        "location": location,
        "log": str(path),
        "encoding": encoding,
        "compressedBytes": compressed,
        "decompressedBytes": decompressed,
        "totalEvents": total_events,
        "badLines": bad_lines,
        "matchedEvents": total_matched,
        "scope": scope,
        "types": sorted(wanted_types) if wanted_types else None,
        "offset": start,
        "hasMore": False,
        "returned": 0,
        "events": [],
        "truncatedBy": None,
        "typeHistogram": dict(histogram.most_common()),
        "firstTime": first_time,
        "lastTime": last_time,
    }
    if scope == "summary":
        result["turns"] = histogram.get("turn/start", 0)
        result["frameIndex"] = {
            "total": len(frame_index.get("frames", [])) if frame_index else 1,
            "decompressed": 0 if frame_index else 1,
            "cached": index_cached,
        }
        return result

    used = 0
    selected: list[dict[str, Any]] = []
    truncated: str | None = None
    has_more = False

    if frame_index is not None:
        frames = frame_index.get("frames") or []
        if start < total_matched and frames:
            matched_before = 0
            start_frame = len(frames)
            for index, frame in enumerate(frames):
                count = _frame_matched_count(frame, wanted_types)
                if matched_before + count > start:
                    start_frame = index
                    break
                matched_before += count
            if start_frame < len(frames):
                # A frame may begin mid-line; include preceding frames until
                # a clean line boundary so the first event parses intact.
                while start_frame > 0 and not frames[start_frame].get("clean", True):
                    start_frame -= 1
                    matched_before -= _frame_matched_count(frames[start_frame], wanted_types)
                skip = max(0, start - matched_before)
                decompressor = _zstd.ZstdDecompressor()
                pending = b""
                stopped = False
                with path.open("rb") as handle:
                    for frame_idx in range(start_frame, len(frames)):
                        frame = frames[frame_idx]
                        handle.seek(int(frame["off"]))
                        chunk = handle.read(int(frame["comp"]))
                        obj = decompressor.decompressobj()
                        output = obj.decompress(chunk)
                        frames_decompressed += 1
                        if not obj.eof:
                            raise ReadError("read_error", "zstd frame did not terminate cleanly")
                        pending += output
                        lines = pending.split(b"\n")
                        pending = lines.pop()
                        for line in lines:
                            if not line.strip():
                                continue
                            try:
                                event = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(event, dict):
                                continue
                            if wanted_types is not None and str(event.get("type", "?")) not in wanted_types:
                                continue
                            if skip > 0:
                                skip -= 1
                                continue
                            if len(selected) >= cap:
                                truncated = "limit"
                                has_more = True
                                stopped = True
                                break
                            row = compact_event(event, include_reasoning=include_reasoning)
                            cost = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                            if used + cost > byte_cap:
                                truncated = "maxBytes"
                                has_more = True
                                stopped = True
                                break
                            used += cost
                            selected.append(row)
                        if stopped:
                            break
                    if not stopped and pending.strip():
                        try:
                            event = json.loads(pending)
                        except ValueError:
                            event = None
                        if isinstance(event, dict) and (
                                wanted_types is None
                                or str(event.get("type", "?")) in wanted_types):
                            if skip > 0:
                                skip -= 1
                            elif len(selected) >= cap:
                                truncated = "limit"
                                has_more = True
                            else:
                                row = compact_event(event, include_reasoning=include_reasoning)
                                cost = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                                if used + cost > byte_cap:
                                    truncated = "maxBytes"
                                    has_more = True
                                else:
                                    used += cost
                                    selected.append(row)
    else:
        matched = [event for event in (jsonl_events or [])
                   if wanted_types is None or str(event.get("type", "?")) in wanted_types]
        for event in matched[start:]:
            if len(selected) >= cap:
                truncated = "limit"
                has_more = True
                break
            row = compact_event(event, include_reasoning=include_reasoning)
            cost = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
            if used + cost > byte_cap:
                truncated = "maxBytes"
                has_more = True
                break
            used += cost
            selected.append(row)

    result["events"] = selected
    result["returned"] = len(selected)
    result["truncatedBy"] = truncated
    result["hasMore"] = has_more
    result["returnedBytes"] = used
    result["frameIndex"] = {
        "total": len(frame_index.get("frames", [])) if frame_index else 1,
        "decompressed": frames_decompressed if frame_index else 1,
        "cached": index_cached,
    }
    return result
