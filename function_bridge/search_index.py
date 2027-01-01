"""Derived SQLite FTS5 index for cached session bodies (``search.db``).

The index is strictly derived data: ``meta.json`` and ``sessions/*.json`` stay
the source of truth and deleting ``search.db`` only forces a rebuild. It is
synced after ingest and after an access-time cache write; pruning, tombstone
removal and cloud-snapshot replacement flow through ``ingest`` and therefore
delete index rows too.

Spike decision (scripts/fts5_spike.py, 72 bodies / 17.25 MB text):
- default FTS5: 21.91 MB, 0.22 ms median query, snippet + in-place delete/update
- contentless: 6.27 MB; contentless+detail=none: 2.02 MB. Both reject DELETE
  (old tokens are required for the special delete command) and snippet()
  returns NULL.
Default FTS5 is chosen so incremental updates and snippets stay correct; the
storage tradeoff is reported by the spike script.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

from .retrieval import (
    CJK_CHAR_RE, CJK_RUN_RE, CJK_STOP_BIGRAMS, CJK_STOP_CHARS, LATIN_RE,
    LATIN_STOP, tokenize_query,
)
from .session_index import AGENT_IDS

SEARCH_INDEX_VERSION = 2
INDEX_FILENAME = "search.db"
CANDIDATE_LIMIT = 400


def index_path(database_root: Path) -> Path:
    return Path(database_root) / INDEX_FILENAME


def index_tokens(text: str) -> list[str]:
    """Latin words + CJK bigrams, stopwords removed, no query-length cap."""
    low = str(text).lower()
    tokens: list[str] = []
    for word in LATIN_RE.findall(low):
        if len(word) >= 2 and word not in LATIN_STOP:
            tokens.append(word)
    for run in CJK_RUN_RE.findall(low):
        # Include single CJK chars too so single-character queries can use the
        # FTS index instead of falling back to a full JSON scan (D08).
        for char in run:
            if char not in CJK_STOP_CHARS:
                tokens.append(char)
        for index in range(len(run) - 1):
            bigram = run[index:index + 2]
            if bigram not in CJK_STOP_BIGRAMS:
                tokens.append(bigram)
    return tokens


def session_body(events: Any) -> str:
    """Same text extraction as ``LocalDatabase.search_bodies``."""
    if not isinstance(events, list) or not events:
        return ""
    chunks: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        text = event.get("text")
        if isinstance(text, str) and text:
            chunks.append(text)
        for key in ("intent", "outcome"):
            value = event.get(key)
            if isinstance(value, str) and value:
                chunks.append(value)
        for key in ("actions", "learnings"):
            value = event.get(key)
            if isinstance(value, list):
                chunks.extend(str(item) for item in value if isinstance(item, str))
    return "\n".join(chunks)


def _open_write(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=5.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def _open_read(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    con.execute("PRAGMA busy_timeout=5000")
    return con


def _ensure_schema(con: sqlite3.Connection) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS index_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = con.execute("SELECT value FROM index_meta WHERE key='version'").fetchone()
    if row is not None and str(row[0]) != str(SEARCH_INDEX_VERSION):
        con.execute("DROP TABLE IF EXISTS docs")
        con.execute("DROP TABLE IF EXISTS sessions")
        con.execute("DELETE FROM index_meta")
    con.execute("""
        CREATE TABLE IF NOT EXISTS sessions(
            rowid INTEGER PRIMARY KEY AUTOINCREMENT,
            agent TEXT NOT NULL,
            session_id TEXT NOT NULL,
            title TEXT,
            workspace TEXT,
            updated_at TEXT,
            fingerprint TEXT NOT NULL,
            body_len INTEGER NOT NULL,
            searchable INTEGER NOT NULL,
            events_cached INTEGER NOT NULL,
            UNIQUE(agent, session_id)
        )
    """)
    con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(tokens)")
    con.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES('version', ?)",
                (str(SEARCH_INDEX_VERSION),))


def _load_meta(database_root: Path) -> dict[tuple[str, str], dict[str, Any]]:
    meta: dict[tuple[str, str], dict[str, Any]] = {}
    for path in sorted(database_root.glob("*/meta.json")):
        agent = path.parent.name
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for record in doc.get("records", []) if isinstance(doc, dict) else []:
            if isinstance(record, dict) and record.get("canonicalSessionId"):
                meta[(agent, str(record["canonicalSessionId"]))] = record
    return meta


def _fingerprint(path: Path) -> str:
    stat = path.stat()
    return f"{stat.st_mtime_ns}:{stat.st_size}"


def sync_search_index(database_root: Path, *, only: Iterable[tuple[str, str]] | None = None,
                      force: bool = False, acquire_lock: bool = True,
                      timeout: float = 10.0, deadline: float | None = None) -> dict[str, Any]:
    """Incrementally sync ``search.db`` from cached session files.

    ``only`` updates just those ``(agent, sessionId)`` rows (access-time
    write); otherwise every cached file is checked and rows for files that no
    longer exist (prune/tombstone/cloud removal) are deleted.
    """
    database_root = Path(database_root)
    if acquire_lock:
        from .local_db import _database_write_lock  # lazy: avoid import cycle
        try:
            with _database_write_lock(database_root, timeout=timeout):
                return _sync_locked(database_root, only=only, force=force, deadline=deadline)
        except TimeoutError:
            return {"skipped": "write_locked"}
    return _sync_locked(database_root, only=only, force=force, deadline=deadline)


def _sync_locked(database_root: Path, *, only: Iterable[tuple[str, str]] | None,
                 force: bool, deadline: float | None) -> dict[str, Any]:
    started = time.time()
    if deadline is not None and started >= deadline:
        return {"skipped": "deadline"}
    targets = set(only) if only is not None else None
    meta = _load_meta(database_root)
    path = index_path(database_root)
    con = _open_write(path)
    try:
        _ensure_schema(con)
        existing: dict[tuple[str, str], tuple[int, str, int, int]] = {}
        for rowid, agent, session_id, fingerprint, searchable, events_cached in con.execute(
                "SELECT rowid, agent, session_id, fingerprint, searchable, events_cached FROM sessions"):
            existing[(str(agent), str(session_id))] = (
                int(rowid), str(fingerprint), int(searchable), int(events_cached))
        live: set[tuple[str, str]] = set()
        updated = 0
        unchanged = 0
        scanned = 0
        without_body = 0
        truncated = False
        for agent_dir in sorted(database_root.iterdir()):
            if not agent_dir.is_dir():
                continue
            agent = agent_dir.name
            sessions_dir = agent_dir / "sessions"
            if not sessions_dir.is_dir():
                continue
            for cache_path in sorted(sessions_dir.glob("*.json")):
                session_id = cache_path.stem
                key = (agent, session_id)
                if targets is not None and key not in targets:
                    continue
                try:
                    fingerprint = _fingerprint(cache_path)
                except OSError:
                    continue
                previous = existing.get(key)
                if not force and previous is not None and previous[1] == fingerprint:
                    live.add(key)
                    unchanged += 1
                    if previous[2]:
                        scanned += 1
                    else:
                        without_body += 1
                    continue
                if deadline is not None and time.time() >= deadline:
                    # Keep whatever was already indexed; do not partially delete.
                    truncated = True
                    if previous is not None:
                        live.add(key)
                    continue
                try:
                    doc = json.loads(cache_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    if previous is not None:
                        live.add(key)
                    continue
                events = doc.get("events") if isinstance(doc, dict) else None
                events_cached = 1 if isinstance(events, list) and events else 0
                body = session_body(events)
                record = meta.get(key) or {}
                title = record.get("title") or ""
                workspace = record.get("workspace") or ""
                # Index title/workspace tokens too: the JSON backend scores
                # metadata (title channel / n-gram coverage), so candidates
                # must include metadata-only matches for top-k equivalence.
                tokens = ""
                if body:
                    all_tokens = index_tokens(body) + index_tokens(f"{title}\n{workspace}")
                    tokens = " ".join(all_tokens)
                searchable = 1 if tokens else 0
                if events_cached:
                    scanned += 1
                else:
                    without_body += 1
                updated_at = record.get("updatedAt") or (doc.get("cachedAt") if isinstance(doc, dict) else None)
                live.add(key)
                if previous is None:
                    cursor = con.execute(
                        "INSERT INTO sessions(agent, session_id, title, workspace, updated_at, "
                        "fingerprint, body_len, searchable, events_cached) VALUES(?,?,?,?,?,?,?,?,?)",
                        (agent, session_id, title, workspace, updated_at, fingerprint,
                         len(body), searchable, events_cached))
                    rowid = int(cursor.lastrowid)
                    if searchable:
                        con.execute("INSERT INTO docs(rowid, tokens) VALUES(?, ?)", (rowid, tokens))
                else:
                    rowid = previous[0]
                    con.execute(
                        "UPDATE sessions SET title=?, workspace=?, updated_at=?, fingerprint=?, "
                        "body_len=?, searchable=?, events_cached=? WHERE rowid=?",
                        (title, workspace, updated_at, fingerprint, len(body), searchable,
                         events_cached, rowid))
                    con.execute("DELETE FROM docs WHERE rowid=?", (rowid,))
                    if searchable:
                        con.execute("INSERT INTO docs(rowid, tokens) VALUES(?, ?)", (rowid, tokens))
                updated += 1
        deleted = 0
        if targets is None:
            for key, (rowid, _fp, _searchable, _events) in existing.items():
                if key not in live:
                    con.execute("DELETE FROM docs WHERE rowid=?", (rowid,))
                    con.execute("DELETE FROM sessions WHERE rowid=?", (rowid,))
                    deleted += 1
        table_counts = {
            "indexedSessions": str(con.execute(
                "SELECT count(*) FROM sessions WHERE searchable=1").fetchone()[0]),
            "scannedSessions": str(con.execute(
                "SELECT count(*) FROM sessions WHERE events_cached=1").fetchone()[0]),
            "sessionsWithoutBody": str(con.execute(
                "SELECT count(*) FROM sessions WHERE events_cached=0").fetchone()[0]),
            "cachedSessions": str(con.execute("SELECT count(*) FROM sessions").fetchone()[0]),
            "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if targets is None and not truncated:
            for key, value in table_counts.items():
                con.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES(?, ?)", (key, value))
        else:
            # Single-row update or deadline-truncated sync: refresh derived
            # counts from the table without touching cached/updatedAt.
            for key in ("indexedSessions", "scannedSessions", "sessionsWithoutBody", "cachedSessions"):
                con.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES(?, ?)",
                            (key, table_counts[key]))
        # Per-agent counters so agent-scoped searches report matching numbers.
        for agent in AGENT_IDS:
            indexed = con.execute(
                "SELECT count(*) FROM sessions WHERE agent=? AND searchable=1", (agent,)).fetchone()[0]
            scanned_agent = con.execute(
                "SELECT count(*) FROM sessions WHERE agent=? AND events_cached=1", (agent,)).fetchone()[0]
            without_agent = con.execute(
                "SELECT count(*) FROM sessions WHERE agent=? AND events_cached=0", (agent,)).fetchone()[0]
            con.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES(?, ?)",
                        (f"agent:{agent}:indexed", str(indexed)))
            con.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES(?, ?)",
                        (f"agent:{agent}:scanned", str(scanned_agent)))
            con.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES(?, ?)",
                        (f"agent:{agent}:withoutBody", str(without_agent)))
        con.commit()
        meta_values = table_counts
        return {
            "backend": "sqlite-fts5",
            "version": SEARCH_INDEX_VERSION,
            "updated": updated,
            "unchanged": unchanged,
            "deleted": deleted,
            "scannedSessions": scanned,
            "sessionsWithoutBody": without_body,
            "indexedSessions": int(meta_values["indexedSessions"]),
            "bytes": path.stat().st_size if path.exists() else 0,
            "durationMs": round((time.time() - started) * 1000.0, 1),
        }
    finally:
        con.close()


def search_candidates(database_root: Path, query: str, *,
                      limit: int = CANDIDATE_LIMIT) -> dict[str, Any] | None:
    """FTS5 candidate lookup; ``None`` means fall back to the JSON scan."""
    path = index_path(database_root)
    if not path.is_file():
        return None
    tokens = tokenize_query(query)
    if not tokens:
        return {"candidates": [], "meta": {}, "tokens": []}
    try:
        con = _open_read(path)
    except sqlite3.Error:
        return None
    try:
        version = con.execute("SELECT value FROM index_meta WHERE key='version'").fetchone()
        if version is None or str(version[0]) != str(SEARCH_INDEX_VERSION):
            return None
        meta = {str(key): str(value) for key, value in con.execute(
            "SELECT key, value FROM index_meta")}
        quoted = ['"' + token.replace('"', '""') + '"' for token in tokens]
        seen: set[tuple[str, str]] = set()
        candidates: list[dict[str, Any]] = []
        truncated = False
        # Strict AND first, then relaxed OR, both ordered by BM25. One extra
        # row per expression detects a capped list: callers must then use the
        # full JSON scan instead of silently reranking a partial pool (BM25
        # order is not the RRF order, so the dropped tail can contain top-k
        # documents).
        for expression in (" AND ".join(quoted), " OR ".join(quoted)):
            rows = con.execute(
                "SELECT s.agent, s.session_id, s.title, s.workspace, s.updated_at "
                "FROM docs JOIN sessions s ON s.rowid = docs.rowid "
                "WHERE docs MATCH ? ORDER BY bm25(docs) LIMIT ?",
                (expression, limit + 1)).fetchall()
            if len(rows) > limit:
                truncated = True
                rows = rows[:limit]
            for agent, session_id, title, workspace, updated_at in rows:
                key = (str(agent), str(session_id))
                if key in seen:
                    continue
                seen.add(key)
                candidates.append({
                    "agent": str(agent),
                    "sessionId": str(session_id),
                    "title": title or "",
                    "workspace": workspace or "",
                    "updatedAt": updated_at,
                })
        return {"candidates": candidates, "meta": meta, "tokens": tokens,
                "truncated": truncated}
    except sqlite3.Error:
        return None
    finally:
        con.close()


def token_document_frequency(database_root: Path, tokens: Iterable[str]) -> dict[str, Any] | None:
    """Global document frequency for query tokens from the FTS index.

    Candidate pools are already query-filtered; measuring how common a token is
    within that pool makes every matched token look generic. DF must be read
    from the whole searchable corpus instead (used by recall's confidence gate).
    """
    path = index_path(database_root)
    if not path.is_file():
        return None
    try:
        con = _open_read(path)
    except sqlite3.Error:
        return None
    try:
        total = int(con.execute("SELECT count(*) FROM docs").fetchone()[0])
        if total <= 0:
            return None
        df: dict[str, int] = {}
        for token in tokens:
            if not token:
                continue
            quoted = '"' + str(token).replace('"', '""') + '"'
            try:
                count = con.execute(
                    "SELECT count(*) FROM docs WHERE docs MATCH ?", (quoted,)
                ).fetchone()[0]
            except sqlite3.Error:
                count = 0
            df[str(token)] = int(count)
        return {"documents": total, "df": df}
    finally:
        con.close()


def search_index_status(database_root: Path) -> dict[str, Any]:
    path = index_path(database_root)
    if not path.is_file():
        return {"exists": False, "path": str(path)}
    try:
        con = _open_read(path)
        try:
            meta = {str(key): str(value) for key, value in con.execute(
                "SELECT key, value FROM index_meta")}
            rows = con.execute("SELECT count(*) FROM sessions").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error as error:
        return {"exists": True, "path": str(path), "error": str(error)}
    return {
        "exists": True,
        "path": str(path),
        "bytes": path.stat().st_size,
        "rows": int(rows),
        "meta": meta,
    }


__all__ = [
    "SEARCH_INDEX_VERSION", "INDEX_FILENAME", "CANDIDATE_LIMIT",
    "index_path", "index_tokens", "session_body",
    "sync_search_index", "search_candidates", "search_index_status",
    "token_document_frequency",
]
