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
* `session.v4.jsonl.zstd` is a **concatenation of zstd frames**, one frame
  per NDJSON event. `ZstdDecompressor().decompress()` returns only the FIRST
  frame (a 6.35 MB log yields a 186-byte `session` header). Use
  `stream_reader()` to get the whole stream.
* Event shape: `{"type": ..., "seq": ..., "time": ..., "data": {...}}`.
  Message events carry text in
    - `user/message`:      `data.content[]`
    - `assistant/message`: `data.message.content[]`
  where each content part is `{"type": "text"|"reasoning"|..., "text": "..."}`.
* Deleted sessions live in `~/.dsh/trash/<id>-<timestamp>/<slug>/<id>/`;
  they are NOT in the bridge's `sessions()` index.

Safety model
------------
Read-only. Never writes to a session directory, never decompresses beyond a
fixed ceiling, never returns more than `maxBytes` of text, and never puts event
text into the audit journal. The HTTP bearer token still gates the request.
"""
from __future__ import annotations

import io
import json
import re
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
) -> dict[str, Any]:
    """Read bounded events from one session log. Pure read; raises ReadError."""
    if scope not in SCOPES:
        raise ReadError("bad_request", f"scope must be one of {sorted(SCOPES)}")
    wanted_types: set[str] | None = None
    if isinstance(types, list) and types:
        wanted_types = {str(item) for item in types}
    elif scope == "messages":
        wanted_types = set(MESSAGE_TYPES)

    cap = _clamp_int(limit, DEFAULT_LIMIT, 1, MAX_LIMIT)
    start = _clamp_int(offset, 0, 0, 10_000_000)
    byte_cap = _clamp_int(max_bytes, DEFAULT_MAX_BYTES, 1, MAX_MAX_BYTES)

    found = find_log(dsh_home, session_id, include_trash=include_trash)
    if found is None:
        hint = "" if include_trash else " (try includeTrash=true for deleted sessions)"
        raise ReadError("no_session_log", "no session log for this id" + hint)
    path, location = found
    try:
        text, compressed, decompressed, encoding = _decompress(path)
    except ReadError:
        raise
    except (OSError, ValueError) as error:
        raise ReadError("read_error", f"could not read session log: {error}") from error

    events: list[dict[str, Any]] = []
    histogram: Counter[str] = Counter()
    bad_lines = 0
    first_time: int | None = None
    last_time: int | None = None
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
        events.append(event)

    matched = [event for event in events
               if wanted_types is None or str(event.get("type", "?")) in wanted_types]
    total_matched = len(matched)

    result: dict[str, Any] = {
        "sessionId": session_id,
        "source": "filesystem",
        "location": location,
        "log": str(path),
        "encoding": encoding,
        "compressedBytes": compressed,
        "decompressedBytes": decompressed,
        "totalEvents": len(events),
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
        return result

    used = 0
    selected: list[dict[str, Any]] = []
    truncated: str | None = None
    for event in matched[start:]:
        if len(selected) >= cap:
            truncated = "limit"
            result["hasMore"] = True
            break
        row = compact_event(event, include_reasoning=include_reasoning)
        cost = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        if used + cost > byte_cap:
            truncated = "maxBytes"
            result["hasMore"] = True
            break
        used += cost
        selected.append(row)
    result["events"] = selected
    result["returned"] = len(selected)
    result["truncatedBy"] = truncated
    result["returnedBytes"] = used
    return result
