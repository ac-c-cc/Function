#!/usr/bin/env python3
"""Measure FTS5 storage shapes on real cached session bodies (read-only).

Run with TEMP/TMP pointed outside the workspace if needed:
    python scripts/fts5_spike.py --database E:/function/bridge/database
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from function_bridge.retrieval import CJK_RUN_RE, LATIN_RE, tokenize_query  # noqa: E402

SAMPLE_QUERIES = [
    "会话记录读取优化",
    "我下午想喝点冰的咖啡",
    "bridge",
    "退出",
    "workbuddy",
    "云端会话导入",
    "中文分词和多路召回",
    "definitely-absent-term",
]


def index_tokens(text: str) -> list[str]:
    text = text.lower()
    tokens = [word for word in LATIN_RE.findall(text) if len(word) >= 2]
    for run in CJK_RUN_RE.findall(text):
        tokens.extend(run[index:index + 2] for index in range(len(run) - 1))
    return tokens


def collect_bodies(database: Path) -> list[tuple[str, str, str]]:
    """(key, title, body) from cached session JSON files."""
    rows: list[tuple[str, str, str]] = []
    for path in sorted(database.glob("*/sessions/*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        events = doc.get("events")
        if not isinstance(events, list) or not events:
            continue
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
        body = "\n".join(chunks)
        if body:
            rows.append((f"{path.parent.parent.name}/{path.stem}", "", body))
    return rows


def fts_query(tokens: list[str], operator: str = " OR ") -> str:
    quoted = ['"' + token.replace('"', '""') + '"' for token in tokens]
    return operator.join(quoted) if quoted else '""'


def measure(rows: list[tuple[str, str, str]], config: str, tmp: Path) -> dict:
    db_path = tmp / f"spike_{config}.db"
    if db_path.exists():
        db_path.unlink()
    con = sqlite3.connect(db_path)
    if config == "default":
        con.execute("CREATE VIRTUAL TABLE docs USING fts5(tokens)")
    elif config == "contentless":
        con.execute("CREATE VIRTUAL TABLE docs USING fts5(tokens, content='')")
    elif config == "contentless_none":
        con.execute("CREATE VIRTUAL TABLE docs USING fts5(tokens, content='', detail=none)")
    else:
        raise ValueError(config)
    started = time.perf_counter()
    for key, _title, body in rows:
        con.execute("INSERT INTO docs(tokens) VALUES (?)", (" ".join(index_tokens(body)),))
    con.commit()
    build_ms = (time.perf_counter() - started) * 1000.0
    con.close()
    size = db_path.stat().st_size
    # Reopen and time queries.
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    latencies: list[float] = []
    hit_counts: list[int] = []
    snippet_ok = None
    for query in SAMPLE_QUERIES:
        tokens = tokenize_query(query)
        if not tokens:
            continue
        sql = f"SELECT rowid, bm25(docs) FROM docs WHERE docs MATCH ? ORDER BY bm25(docs) LIMIT 5"
        started = time.perf_counter()
        rows_hit = con.execute(sql, (fts_query(tokens),)).fetchall()
        latencies.append((time.perf_counter() - started) * 1000.0)
        hit_counts.append(len(rows_hit))
    try:
        snippet_row = con.execute(
            "SELECT snippet(docs, 0, '[', ']', '...', 8) FROM docs WHERE docs MATCH ? LIMIT 1",
            (fts_query(tokenize_query("会话记录读取优化")),)).fetchone()
        snippet_ok = bool(snippet_row and snippet_row[0])
    except sqlite3.Error:
        snippet_ok = False
    con.close()
    ordered = sorted(latencies)
    return {
        "config": config,
        "sessions": len(rows),
        "buildMs": round(build_ms, 1),
        "sizeBytes": size,
        "sizeMB": round(size / (1024 * 1024), 2),
        "queryMedianMs": round(statistics.median(ordered), 2) if ordered else 0.0,
        "queryP95Ms": round(ordered[min(len(ordered) - 1, int(round((len(ordered) - 1) * 0.95)))], 2) if ordered else 0.0,
        "hits": hit_counts,
        "snippetSupported": snippet_ok,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="E:/function/bridge/database")
    parser.add_argument("--configs", default="default,contentless,contentless_none")
    args = parser.parse_args(argv)
    rows = collect_bodies(Path(args.database))
    text_bytes = sum(len(body.encode("utf-8")) for _, _, body in rows)
    token_count = sum(len(index_tokens(body)) for _, _, body in rows)
    results = []
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        for config in [item.strip() for item in args.configs.split(",") if item.strip()]:
            results.append(measure(rows, config, tmp))
    output = {
        "database": args.database,
        "sessions": len(rows),
        "textBytes": text_bytes,
        "textMB": round(text_bytes / (1024 * 1024), 2),
        "indexedTokens": token_count,
        "configs": results,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
