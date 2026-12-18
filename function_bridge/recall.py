"""Automatic recall: build a query from a conversation tail and search history.

Used by ``POST /v2/recall``. The query is built only from human/assistant
text (tool output, reasoning, injected reminders and previous recall blocks
are stripped) so a recall result cannot feed back into the next query.
The module is read-only: it never writes a cache or a session file.
"""

from __future__ import annotations

import re
from typing import Any

from .redact import redact_text
from .session_index import canonical_id

DEFAULT_MAX_EVENTS = 8
DEFAULT_MAX_QUERY_CHARS = 1200
DEFAULT_LIMIT = 5
MAX_LIMIT = 20
DEFAULT_MAX_SNIPPET_CHARS = 400
MIN_SNIPPET_CHARS = 80
MAX_SNIPPET_CHARS = 2000

_INJECTION_BLOCK_RE = re.compile(
    r"<(system-reminder|environment_context|recall|memory)[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_INJECTION_PREFIXES = (
    "# agents.md",
    "<system-reminder",
    "<environment",
    "reconstructed-memory",
    "previous conversation summary",
    "memory context",
    "[tool:",
    "tool_result",
    "tool_use",
    "<recall",
)


def clean_recall_text(text: Any) -> str:
    """Strip injected context blocks and tool/memory marker lines."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = _INJECTION_BLOCK_RE.sub(" ", text)
    kept: list[str] = []
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if any(lowered.startswith(prefix) for prefix in _INJECTION_PREFIXES):
            continue
        kept.append(stripped)
    return "\n".join(kept).strip()


def _event_role(event: dict[str, Any]) -> str | None:
    role = str(event.get("role") or "").strip().lower()
    if role in {"user", "assistant"}:
        return role
    kind = str(event.get("type") or "").strip().lower()
    if kind in {"user/message", "user", "human", "input_text"}:
        return "user"
    if kind in {"assistant/message", "assistant", "ai", "output_text"}:
        return "assistant"
    return None


def _event_text(event: dict[str, Any]) -> str:
    text = event.get("text")
    if isinstance(text, str) and text:
        return text
    content = event.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if (isinstance(part, dict) and part.get("type") in {"text", "input_text", "output_text"}
                    and isinstance(part.get("text"), str)):
                parts.append(part["text"])
        return "\n".join(parts)
    return ""


def build_recall_query(events: Any, *, max_events: int = DEFAULT_MAX_EVENTS,
                       max_chars: int = DEFAULT_MAX_QUERY_CHARS) -> dict[str, Any]:
    """Build a tail query from the last ``max_events`` user/assistant texts."""
    if not isinstance(events, list):
        return {"query": "", "eventsUsed": 0}
    tail: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        if _event_role(event) is None:
            continue
        cleaned = clean_recall_text(_event_text(event))
        if cleaned:
            tail.append(cleaned)
    tail = tail[-max(1, max_events):]
    query = "\n".join(tail)
    if len(query) > max_chars:
        query = query[-max_chars:]
    return {"query": query.strip(), "eventsUsed": len(tail)}


def _locate_event(db: Any, agent: str, session_id: str,
                  query_tokens: list[str], fallback: str,
                  max_chars: int) -> dict[str, Any]:
    """Find the first cached event containing a query token for snippet定位."""
    fallback_text = (fallback or "").strip()
    try:
        cached = db.read_cached(agent, session_id) if db is not None else None
    except Exception:
        cached = None
    if cached:
        for event in cached.get("events") or []:
            if not isinstance(event, dict):
                continue
            text = event.get("text")
            if not isinstance(text, str) or not text:
                continue
            low = text.lower()
            for token in query_tokens:
                position = low.find(token)
                if position < 0:
                    continue
                half = max_chars // 2
                start = max(0, position - half)
                end = min(len(text), position + len(token) + half)
                snippet = re.sub(r"\s+", " ", text[start:end]).strip()[:max_chars]
                event_seq = event.get("seq")
                if event_seq is None:
                    event_seq = event.get("id")
                return {
                    "eventSeq": event_seq,
                    "role": event.get("role") or event.get("type"),
                    "text": snippet,
                }
    return {
        "eventSeq": None,
        "role": None,
        "text": re.sub(r"\s+", " ", fallback_text).strip()[:max_chars],
    }


def recall(db: Any, query_text: str, *, agents: list[str],
           exclude: tuple[str, str] | None = None, limit: int = DEFAULT_LIMIT,
           max_snippet_chars: int = DEFAULT_MAX_SNIPPET_CHARS,
           redact: bool = False, query_source: str = "text",
           events_used: int = 0, warnings: list[str] | None = None) -> dict[str, Any]:
    """Search cached bodies for ``query_text`` and return recall candidates."""
    query_text = (query_text or "").strip()
    cap = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    snippet_cap = max(MIN_SNIPPET_CHARS, min(int(max_snippet_chars or DEFAULT_MAX_SNIPPET_CHARS),
                                             MAX_SNIPPET_CHARS))
    warnings = list(warnings or [])
    if not query_text:
        warnings.append("empty_query")
        return {
            "querySource": query_source,
            "queryLength": 0,
            "queryTokens": [],
            "eventsUsed": events_used,
            "agents": agents,
            "excludeSession": list(exclude) if exclude else None,
            "returned": 0,
            "candidates": [],
            "searchBackend": None,
            "searchDegraded": False,
            "warnings": warnings,
            "redacted": bool(redact),
        }
    pool_limit = min(max(cap * 3, 10), 100)
    response = db.search_bodies(query_text, agents=agents, limit=pool_limit)
    query_tokens = list(response.get("queryTokens") or [])
    exclude_key = None
    if exclude is not None:
        exclude_key = (str(exclude[0]), canonical_id(str(exclude[0]), str(exclude[1])))
    seen_sessions: set[tuple[str, str]] = set()
    seen_content: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for row in response.get("results", []):
        agent = str(row.get("agent") or "")
        session_id = str(row.get("sessionId") or "")
        key = (agent, canonical_id(agent, session_id) if session_id else session_id)
        if exclude_key is not None and key == exclude_key:
            continue
        if key in seen_sessions:
            continue
        snippets_source = row.get("snippets") or []
        first_snippet = str(snippets_source[0]) if snippets_source else ""
        signature = re.sub(r"\s+", "", first_snippet.lower())[:120]
        if signature and signature in seen_content:
            continue
        seen_sessions.add(key)
        if signature:
            seen_content.add(signature)
        located = _locate_event(db, agent, session_id, query_tokens,
                                first_snippet, snippet_cap)
        if redact:
            located["text"] = redact_text(located.get("text") or "")[0]
        snippets = [located]
        if len(snippets_source) > 1:
            second_text = str(snippets_source[1])[:snippet_cap]
            if redact:
                second_text = redact_text(second_text)[0]
            if second_text and second_text != located.get("text"):
                snippets.append({"eventSeq": None, "role": None, "text": second_text})
        candidates.append({
            "agent": agent,
            "sessionId": session_id,
            "title": row.get("title"),
            "workspace": row.get("workspace"),
            "fidelity": row.get("fidelity"),
            "cachedAt": row.get("cachedAt"),
            "rankScore": row.get("rankScore"),
            "channels": sorted((row.get("channels") or {}).keys()),
            "snippets": snippets,
            "source": response.get("searchBackend"),
        })
        if len(candidates) >= cap:
            break
    return {
        "querySource": query_source,
        "queryLength": len(query_text),
        "queryTokens": query_tokens,
        "eventsUsed": events_used,
        "agents": agents,
        "excludeSession": list(exclude) if exclude else None,
        "returned": len(candidates),
        "candidates": candidates,
        "searchBackend": response.get("searchBackend"),
        "searchDegraded": bool(response.get("searchDegraded")),
        "warnings": warnings,
        "redacted": bool(redact),
    }


__all__ = [
    "DEFAULT_MAX_EVENTS", "DEFAULT_MAX_QUERY_CHARS", "DEFAULT_LIMIT", "MAX_LIMIT",
    "DEFAULT_MAX_SNIPPET_CHARS", "MIN_SNIPPET_CHARS", "MAX_SNIPPET_CHARS",
    "clean_recall_text", "build_recall_query", "recall",
]
