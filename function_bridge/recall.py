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
    r"<(system-reminder|environment_context|recall|memory|reconstructed-memory|compacted-summary)"
    r"[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_INJECTION_PREFIXES = (
    "# agents.md",
    "<system-reminder",
    "<environment",
    "<reconstructed-memory",
    "reconstructed-memory",
    "previous conversation summary",
    "memory context",
    "[tool:",
    "tool_result",
    "tool_use",
    "<recall",
    "<compacted-summary",
    "(记忆依据:",
    "记忆依据:",
    "the user changed the approval policy",
    "the working directory changed from",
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
    """Build a tail query from the last ``max_events`` user/assistant texts.

    Long assistant messages are capped from the head (their tail is often
    code/tool noise), while the latest user message is preserved when the
    query has to be truncated.
    """
    if not isinstance(events, list):
        return {"query": "", "eventsUsed": 0}
    items: list[tuple[str, str]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        role = _event_role(event)
        if role is None:
            continue
        cleaned = clean_recall_text(_event_text(event))
        if cleaned:
            items.append((role, cleaned))
    selected = items[-max(1, max_events):]
    if not selected:
        return {"query": "", "eventsUsed": 0}
    user_cap = max(120, max_chars // 2)
    assistant_cap = max(120, max_chars // 3)
    chosen: list[tuple[str, str]] = []
    for role, text in selected:
        cap = user_cap if role == "user" else assistant_cap
        chosen.append((role, text[:cap]))
    latest_user_pair = next(((role, text) for role, text in reversed(chosen)
                             if role == "user"), None)
    if latest_user_pair is not None and len(latest_user_pair[1]) >= 20:
        # A substantive latest user instruction is the cleanest recall query;
        # older assistant summaries and troubleshooting turns would otherwise
        # flood tokenization with unrelated technical terms.
        return {"query": latest_user_pair[1][-max_chars:].strip(), "eventsUsed": 1}
    query = "\n".join(text for _, text in chosen)
    latest_user = next((text for role, text in reversed(chosen) if role == "user"), "")
    if len(query) > max_chars:
        if latest_user:
            latest_user = latest_user[-max_chars:]
            budget = max_chars - len(latest_user)
            if budget > 0:
                prefix = "\n".join(text for role, text in chosen
                                   if not (role == "user" and text == latest_user))
                if prefix:
                    query = prefix[-budget:] + "\n" + latest_user
                else:
                    query = latest_user
            else:
                query = latest_user
        else:
            query = query[-max_chars:]
    if len(query) > max_chars:
        query = query[-max_chars:]
    return {"query": query.strip(), "eventsUsed": len(selected)}


def _event_identifier(event: dict[str, Any]) -> Any:
    """Stable per-event locator: DSH uses seq, NDJSON agents use id."""
    value = event.get("seq")
    if value is None:
        value = event.get("id")
    return value


def _matched_event_snippets(db: Any, agent: str, session_id: str,
                            query_tokens: list[str], max_chars: int,
                            limit: int = 2) -> list[dict[str, Any]]:
    """Build snippets from the cached user/assistant events that actually match.

    The search backend already ranked the session; this step only anchors the
    quoted text. It deliberately ignores system prompts, tool results and
    reasoning rows: recall candidates should quote what a person or the
    assistant said, and the event that contains the most distinct query
    tokens is the one whose seq/id is returned. `eventSeq` is therefore the
    matched event's own seq (or id for NDJSON agents), not the first
    occurrence of any token anywhere in the session."""
    try:
        cached = db.read_cached(agent, session_id) if db is not None else None
    except Exception:
        cached = None
    if not cached:
        return []
    tokens = list(dict.fromkeys(str(t) for t in query_tokens if t))
    scored: list[tuple[int, int, int, dict[str, Any], list[int]]] = []
    for index, event in enumerate(cached.get("events") or []):
        if not isinstance(event, dict) or _event_role(event) is None:
            continue
        text = clean_recall_text(_event_text(event)).strip()
        if not text:
            continue
        low = text.lower()
        positions: list[int] = []
        hits = 0
        for token in tokens:
            position = low.find(token)
            if position >= 0:
                positions.append(position)
                hits += min(low.count(token), 10)
        if not positions:
            continue
        scored.append((len(positions), hits, index, event, positions))
    scored.sort(key=lambda item: (-item[0], -item[1], -item[2]))
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _distinct, _hits, _index, event, positions in scored:
        text = clean_recall_text(_event_text(event)).strip()
        start = max(0, positions[0] - max_chars // 2)
        end = min(len(text), start + max_chars)
        start = max(0, end - max_chars)
        snippet = re.sub(r"\s+", " ", text[start:end]).strip()[:max_chars]
        key = snippet.lower()
        if not snippet or key in seen:
            continue
        seen.add(key)
        out.append({
            "eventSeq": _event_identifier(event),
            "role": event.get("role") or event.get("type"),
            "text": snippet,
        })
        if len(out) >= limit:
            break
    return out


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
        snippets = _matched_event_snippets(
            db, agent, session_id, query_tokens, snippet_cap, limit=2)
        if not snippets:
            # No user/assistant event carries a query token (e.g. a title-only
            # match): keep a cleaned search snippet, but say plainly that it
            # has no event locator. Injected-only matches are dropped.
            for raw in snippets_source[:2]:
                text = clean_recall_text(str(raw))[:snippet_cap]
                if text:
                    snippets.append({"eventSeq": None, "role": None, "text": text})
            if not snippets:
                continue
        if redact:
            for snippet in snippets:
                snippet["text"] = redact_text(snippet.get("text") or "")[0]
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
