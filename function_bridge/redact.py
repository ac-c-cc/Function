"""Best-effort secret redaction for cross-agent read/search output.

Redaction is opt-in for the full token (`redact: true`) and on by default for
scoped/read-only credentials, so a narrow token never leaks broad secrets.
It is intentionally conservative: only high-confidence token shapes and
`key=value` credential assignments are masked; ordinary prose is untouched.
"""
from __future__ import annotations

import re
from typing import Any

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bg(?:hp|ho|hu|hs|hr)_[A-Za-z0-9]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|secret|password|passwd|pwd|cookie)\s*[:=]\s*[^\s,;\"']{6,}"), r"\1=[REDACTED]"),
    # JSON-quoted assignments: {"password": "hunter2-secret"} (workbuddy rawInput
    # is merged into event text as JSON, which the unquoted pattern missed).
    (re.compile(r'(?i)("(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|secret|password|passwd|pwd|cookie)"\s*:\s*")([^"]{6,})(")'), r"\1[REDACTED]\3"),
    (re.compile(r"(?i)\bauthorization\s*[:=]\s*[^\r\n]{6,}"), "authorization: [REDACTED]"),
]

_OUTER_KEYS = ("text", "intent", "outcome")
_LIST_KEYS = ("actions", "learnings")


def redact_text(text: str) -> tuple[str, int]:
    """Return (redacted_text, replacements) for one string."""
    if not isinstance(text, str) or not text:
        return text, 0
    total = 0
    for pattern, repl in _PATTERNS:
        text, count = pattern.subn(repl, text)
        total += count
    return text, total


def redact_event(event: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Return a redacted copy of a normalised event and the replacement count."""
    if not isinstance(event, dict):
        return event, 0
    out = dict(event)
    total = 0
    for key in _OUTER_KEYS:
        value = out.get(key)
        if isinstance(value, str):
            new_value, count = redact_text(value)
            if count:
                out[key] = new_value
                total += count
    for key in _LIST_KEYS:
        value = out.get(key)
        if isinstance(value, list):
            new_items = []
            for item in value:
                if isinstance(item, str):
                    new_item, count = redact_text(item)
                    total += count
                    new_items.append(new_item)
                else:
                    new_items.append(item)
            out[key] = new_items
    return out, total


def redact_events(events: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Redact a list of events; returns (events, replacements)."""
    out: list[dict[str, Any]] = []
    total = 0
    for event in events:
        if isinstance(event, dict):
            new_event, count = redact_event(event)
            out.append(new_event)
            total += count
        else:
            out.append(event)
    return out, total


__all__ = ["redact_text", "redact_event", "redact_events"]
