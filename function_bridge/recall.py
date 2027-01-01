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
# Protocol wrappers (WorkBuddy/Trae transcripts and similar exports) wrap the
# real human/assistant text. Strip only the tags so the enclosed text survives.
_WRAPPER_TAG_RE = re.compile(
    r"</?(?:user_query|assistant_response|assistant|analysis|thinking|tool_call|"
    r"tool_result|tool_use|function_calls|function_results|user|human|system|"
    r"input_text|output_text)(?:\s[^>]*)?>",
    re.IGNORECASE,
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
    # DSH injects these as user-role messages. Newer events carry
    # sourceKind; these prefixes are the fallback for older/cached events.
    "current runtime context",
    "time sampled while preparing",
    "current dsh file policy",
    "current working directory:",
    "delegation depth for",
    "approval prompts are disabled in this session",
    "browser time zone for this request",
    "the following information describes your current session",
    "this is an automatically generated checkpoint",
    "[model changed:",
    "the following skills are available in this session",
    "⏵",
)
_PATH_START_RE = re.compile(
    r"^(?:@?)(?:[A-Za-z]:[\\/]|\\\\|/|~/|~[\\/]|https?://|file://|\.{1,2}[\\/])",
    re.IGNORECASE,
)
# One regex instead of lowering every (possibly very long) line just to test
# a fixed prefix list; snippet matching cleans many large assistant events.
_INJECTION_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(re.escape(prefix) for prefix in _INJECTION_PREFIXES) + r")",
    re.IGNORECASE,
)


def clean_recall_text(text: Any) -> str:
    """Strip injected context blocks and tool/memory marker lines."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = _WRAPPER_TAG_RE.sub(" ", _INJECTION_BLOCK_RE.sub(" ", text))
    kept: list[str] = []
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _INJECTION_PREFIX_RE.match(stripped):
            continue
        kept.append(stripped)
    return "\n".join(kept).strip()


def clip_query_text(text: str, max_chars: int) -> str:
    """Bound a query without cutting a Latin word in half.

    Prefer the last whitespace/punctuation boundary in the final third of the
    budget. CJK text without boundaries still falls back to a character cut.
    """
    value = str(text or "")
    if max_chars <= 0 or not value:
        return ""
    if len(value) <= max_chars:
        return value
    cut = value[:max_chars]
    boundary = max(cut.rfind(ch) for ch in " \n\t,;.!?，。；！？、")
    if boundary >= max(1, max_chars // 3):
        cut = cut[:boundary]
    return cut.rstrip(" \t\n,.;，。；")


def _clip_query_tail(text: str, max_chars: int) -> str:
    """Bound a tail without starting in the middle of a Latin word when possible."""
    value = str(text or "")
    if max_chars <= 0 or not value:
        return ""
    if len(value) <= max_chars:
        return value
    cut = value[-max_chars:]
    if (len(value) > max_chars and re.match(r"[A-Za-z0-9_]", cut[:1] or "")
            and re.match(r"[A-Za-z0-9_]", value[-max_chars - 1])):
        boundary = re.search(r"[\s,.;!?，。；！？、]", cut)
        if boundary and boundary.start() < max(1, max_chars // 2):
            cut = cut[boundary.start() + 1:]
    return cut.strip()


def _event_source_kind(event: dict[str, Any]) -> str | None:
    """DSH event source kind (user, runtime-context, time-context, ...)."""
    kind = event.get("sourceKind")
    if isinstance(kind, str) and kind:
        return kind
    source = event.get("source")
    if isinstance(source, dict):
        value = source.get("kind")
        if isinstance(value, str) and value:
            return value
    return None


def _is_synthetic_user(event: dict[str, Any], role: str) -> bool:
    return role == "user" and _event_source_kind(event) not in (None, "user")


def _event_role(event: dict[str, Any]) -> str | None:
    role = str(event.get("role") or "").strip().lower()
    kind = str(event.get("type") or "").strip().lower()
    if kind in {"summary", "turn-summary"}:
        return "summary"
    if role in {"user", "assistant"}:
        if _is_synthetic_user(event, role):
            return None
        return role
    if kind in {"user/message", "user", "human", "input_text"}:
        if _is_synthetic_user(event, "user"):
            return None
        return "user"
    if kind in {"assistant/message", "assistant", "ai", "output_text"}:
        return "assistant"
    return None


def _summary_text(event: dict[str, Any]) -> str:
    pieces: list[str] = []
    for key in ("intent", "outcome"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            pieces.append(value.strip())
    for key in ("actions", "learnings"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            pieces.append(value.strip())
        elif isinstance(value, list):
            pieces.extend(str(item).strip() for item in value if str(item).strip())
    return "\n".join(pieces)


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
        if parts:
            return "\n".join(parts)
    # Trae turn-summary events have no text/content; intent, outcome, actions
    # and learnings are the searchable body extracted by the cache layer.
    if str(event.get("type") or "").strip().lower() in {"summary", "turn-summary"}:
        return _summary_text(event)
    return ""


def _looks_like_path_or_url_only(text: str) -> bool:
    """True when the whole message is essentially a path/URL, not a question."""
    value = re.sub(r"\s+", " ", (text or "").strip()).strip("`'\"")
    if not value:
        return True
    if not _PATH_START_RE.match(value):
        return False
    return not bool(re.search(r"\s+\S", value))



def build_recall_query(events: Any, *, max_events: int = DEFAULT_MAX_EVENTS,
                       max_chars: int = DEFAULT_MAX_QUERY_CHARS) -> dict[str, Any]:
    """Build a tail query from the last ``max_events`` substantive events.

    Synthetic DSH user-role context (runtime/time/skill/checkpoint) is
    excluded by sourceKind before query construction. A substantive latest
    user question is preferred when it is real user text; path-only, URL-only
    or short acknowledgements fall back to the recent conversational tail.
    Trae ``type=summary`` events contribute their intent/outcome text.
    """
    empty = {"query": "", "eventsUsed": 0, "truncated": False}
    if not isinstance(events, list):
        return empty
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
        return empty
    user_cap = max(120, max_chars // 2)
    assistant_cap = max(120, max_chars // 3)
    truncated = False
    chosen: list[tuple[str, str]] = []
    chosen_clipped: list[bool] = []
    for role, text in selected:
        cap = user_cap if role == "user" else assistant_cap
        clipped = len(text) > cap
        if clipped:
            truncated = True
        chosen.append((role, clip_query_text(text, cap)))
        chosen_clipped.append(clipped)
    latest_user_index = next(
        (index for index in range(len(chosen) - 1, -1, -1) if chosen[index][0] == "user"),
        None)
    latest_user_pair = chosen[latest_user_index] if latest_user_index is not None else None
    if (latest_user_pair is not None and len(latest_user_pair[1]) >= 20
            and not _looks_like_path_or_url_only(latest_user_pair[1])):
        # A substantive latest human instruction is the cleanest recall query.
        # Path/URL-only, synthetic and short acknowledgements are not: let the
        # tail join below provide their conversational context instead.
        # Only this message's own clipping counts as query truncation: an
        # earlier, unused long assistant message must not raise the warning
        # when the final query is just the short user instruction (R6).
        text = latest_user_pair[1]
        latest_truncated = chosen_clipped[latest_user_index] or len(text) > max_chars
        return {"query": _clip_query_tail(text, max_chars), "eventsUsed": 1,
                "truncated": latest_truncated}
    query = "\n".join(text for _, text in chosen)
    latest_user = next((text for role, text in reversed(chosen) if role == "user"), "")
    if len(query) > max_chars:
        truncated = True
        if latest_user:
            latest_user = _clip_query_tail(latest_user, max_chars)
            budget = max_chars - len(latest_user) - 1
            if budget > 0:
                prefix = "\n".join(text for role, text in chosen
                                   if not (role == "user" and text == latest_user))
                if prefix:
                    query = _clip_query_tail(prefix, budget) + "\n" + latest_user
                else:
                    query = latest_user
            else:
                query = latest_user
        else:
            query = _clip_query_tail(query, max_chars)
    if len(query) > max_chars:
        query = _clip_query_tail(query, max_chars)
    return {"query": query.strip(), "eventsUsed": len(selected),
            "truncated": truncated}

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
    if not tokens:
        return []
    # Cheap prefilter before cleaning/lowercasing every event body: a clean
    # text is a substring of the raw text (tags/injection lines are removed),
    # so an event whose raw text lacks every token cannot match. This keeps
    # large assistant/tool-adjacent histories from paying str.lower() for all
    # events on every recall request (D04 hot path).
    token_hint = re.compile("|".join(re.escape(token) for token in tokens), re.IGNORECASE)
    scored: list[tuple[int, int, int, dict[str, Any], list[int]]] = []
    for index, event in enumerate(cached.get("events") or []):
        if not isinstance(event, dict) or _event_role(event) is None:
            continue
        raw_text = _event_text(event)
        if not raw_text or token_hint.search(raw_text) is None:
            continue
        text = clean_recall_text(raw_text).strip()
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


def _relevance_confidence(matched_tokens: list[str], informative_tokens: list[str],
                          query_token_count: int) -> str:
    """Coarse evidence confidence from matched tokens and corpus rarity.

    A single query token is accepted only when it is informative (rare enough in
    the candidate corpus). Multi-token queries normally need at least two
    matched tokens, an informative token and coverage >= 0.34. As an
    intentionally conservative fallback, a query whose tokens *all* match at
    least two distinct terms stays usable at medium confidence even when every
    token became common as the corpus grew (R7). The absolute 35% DF line still
    decides high versus medium confidence, but no longer suppresses a cohesive
    multi-token query outright. The RRF rankScore alone is not calibrated.
    """
    matched = {str(token) for token in matched_tokens if str(token)}
    informative = {str(token) for token in informative_tokens if str(token)}
    count = int(query_token_count or 0)
    if count <= 0 or not matched:
        return "none"
    if count == 1:
        return "medium" if informative else "low"
    if len(matched) < 2:
        return "low"
    coverage = len(matched) / count
    if not informative:
        # Cohesive multi-token fallback: corpus growth can push all query
        # terms past the absolute DF ceiling; two or more fully matched
        # terms are still real conjunction evidence, but never "high".
        return "medium" if coverage >= 0.999 else "low"
    if coverage >= 0.5:
        return "high"
    if coverage >= 0.34:
        return "medium"
    # A short query can have a lot of cross-boundary CJK bigram noise (e.g.
    # "请回忆退出收尾方案" tokenizes into 7 bigrams); two independent
    # informative matches at >=25% coverage are still usable evidence.
    if coverage >= 0.25 and len(informative) >= 2:
        return "medium"
    return "low"


def _corpus_coverage(db: Any, agents: list[str], response: dict[str, Any] | None = None) -> dict[str, Any]:
    index = getattr(db, "index", None)
    records: list[Any] = []
    if index is not None:
        wanted = set(agents)
        try:
            records = [r for r in index.records_snapshot() if r.agent in wanted]
        except Exception:
            records = []
    searchable = (response or {}).get("scannedSessions")
    without_body = (response or {}).get("sessionsWithoutBody")
    if response is None:
        # Empty query takes no search path, but coverage must keep the same
        # int contract as a normal query instead of flipping to None.
        searchable = 0
        without_body = 0
        root = getattr(db, "root", None)
        if root is not None:
            try:
                from .search_index import search_index_status
                status = search_index_status(root)
            except Exception:
                status = {}
            if isinstance(status, dict) and status.get("exists"):
                meta = status.get("meta") if isinstance(status.get("meta"), dict) else {}
                per_agent = any(f"agent:{agent}:scanned" in meta for agent in agents)
                try:
                    if per_agent:
                        searchable = sum(int(meta.get(f"agent:{agent}:scanned", 0) or 0)
                                         for agent in agents)
                        without_body = sum(int(meta.get(f"agent:{agent}:withoutBody", 0) or 0)
                                           for agent in agents)
                    else:
                        searchable = int(status.get("rows") or 0)
                        without_body = int(meta.get("sessionsWithoutBody", 0) or 0)
                except (TypeError, ValueError):
                    searchable = 0
                    without_body = 0
    return {
        "records": len(records),
        "searchableSessions": searchable,
        "withoutBody": without_body,
        "unreadable": sum(1 for r in records if getattr(r, "state", None) == "unreadable"),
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
            "coverage": _corpus_coverage(db, agents),
            "suppressedLowConfidence": 0,
            "suppressedCandidates": [],
        }
    pool_limit = min(max(cap * 5, 20), 100)
    response = db.search_bodies(query_text, agents=agents, limit=pool_limit)
    query_tokens = list(response.get("queryTokens") or [])
    if not query_tokens:
        warnings.append("low_signal_query")
    exclude_key = None
    if exclude is not None:
        exclude_key = (str(exclude[0]), canonical_id(str(exclude[0]), str(exclude[1])))
    seen_sessions: set[tuple[str, str]] = set()
    seen_content: set[str] = set()
    candidates: list[dict[str, Any]] = []
    suppressed = 0
    suppressed_candidates: list[dict[str, Any]] = []
    for row in response.get("results", []):
        agent = str(row.get("agent") or "")
        session_id = str(row.get("sessionId") or "")
        key = (agent, canonical_id(agent, session_id) if session_id else session_id)
        if exclude_key is not None and key == exclude_key:
            continue
        if key in seen_sessions:
            continue
        matched_tokens = [str(t) for t in (row.get("matchedTokens") or []) if t]
        informative = [str(t) for t in (row.get("informativeMatchedTokens") or []) if t]
        token_count = int(row.get("queryTokenCount") or len(query_tokens))
        confidence = _relevance_confidence(matched_tokens, informative, token_count)
        if confidence == "low":
            suppressed += 1
            if len(suppressed_candidates) < 10:
                suppressed_candidates.append({
                    "agent": agent,
                    "sessionId": session_id,
                    "title": row.get("title"),
                    "rankScore": row.get("rankScore"),
                    "confidence": confidence,
                    "matchedTokens": matched_tokens,
                    "queryTokenCount": token_count,
                    "tokenCoverage": round(len(set(matched_tokens)) / token_count, 4) if token_count else 0.0,
                })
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
            # No user/assistant/summary event carries a query token (e.g. a
            # title-only match): keep a cleaned search snippet, but say plainly
            # that it has no event locator. Injected-only matches are dropped.
            for raw in snippets_source[:2]:
                text = clean_recall_text(str(raw))[:snippet_cap]
                if text:
                    snippets.append({"eventSeq": None, "role": None, "text": text})
            if not snippets:
                continue
        if redact:
            for snippet in snippets:
                snippet["text"] = redact_text(snippet.get("text") or "")[0]
        locator_kind = "event" if any(s.get("eventSeq") is not None for s in snippets) else "snippet"
        evidence_confidence = confidence
        if locator_kind == "snippet" and evidence_confidence == "high":
            # A match only in tool/system text has no user/assistant locator;
            # keep it usable but do not advertise event-level confidence.
            evidence_confidence = "medium"
        candidates.append({
            "agent": agent,
            "sessionId": session_id,
            "title": row.get("title"),
            "workspace": row.get("workspace"),
            "fidelity": row.get("fidelity"),
            "cachedAt": row.get("cachedAt"),
            "updatedAt": row.get("updatedAt"),
            "rankScore": row.get("rankScore"),
            "confidence": evidence_confidence,
            "locatorKind": locator_kind,
            "matchedTokens": matched_tokens,
            "queryTokenCount": token_count,
            "tokenCoverage": round(len(set(matched_tokens)) / token_count, 4) if token_count else 0.0,
            "channels": sorted((row.get("channels") or {}).keys()),
            "snippets": snippets,
            "source": response.get("searchBackend"),
        })
        if len(candidates) >= cap:
            break
    if suppressed:
        warnings.append("low_confidence")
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
        "coverage": _corpus_coverage(db, agents, response),
        "suppressedLowConfidence": suppressed,
        "suppressedCandidates": suppressed_candidates,
    }

__all__ = [
    "DEFAULT_MAX_EVENTS", "DEFAULT_MAX_QUERY_CHARS", "DEFAULT_LIMIT", "MAX_LIMIT",
    "DEFAULT_MAX_SNIPPET_CHARS", "MIN_SNIPPET_CHARS", "MAX_SNIPPET_CHARS",
    "clean_recall_text", "clip_query_text", "build_recall_query", "recall",
]
