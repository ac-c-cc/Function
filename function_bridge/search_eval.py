"""Deterministic search evaluation (legacy vs multi-channel ranking).

The fixture is synthetic and self-contained so evaluation never depends on a
machine's private sessions. ``--database`` adds a read-only coverage report
for a real bridge database (metadata vs cached bodies).
"""

from __future__ import annotations

import json
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from .local_db import LocalDatabase
from .search_index import session_body
from .session_index import AGENT_IDS, SessionIndex, SessionRecord

DEFAULT_FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "search_eval.json"


def load_fixture(path: Path | None = None) -> dict[str, Any]:
    fixture_path = Path(path) if path else DEFAULT_FIXTURE
    return json.loads(fixture_path.read_text(encoding="utf-8"))


def legacy_search(documents: list[dict[str, Any]], query: str, limit: int = 5) -> list[str]:
    """Pre-retrieval whitespace-term AND search (kept as the comparison baseline)."""
    terms = [term for term in (query or "").strip().lower().split() if term]
    if not terms:
        return []
    rows: list[tuple[int, str]] = []
    for doc in documents:
        body = str(doc.get("text") or "").lower()
        meta = (str(doc.get("title") or "") + "\n" + str(doc.get("workspace") or "")).lower()
        counts = {term: body.count(term) for term in terms}
        title_hits = {term: meta.count(term) for term in terms}
        if not all(counts[term] > 0 or title_hits[term] > 0 for term in terms):
            continue
        score = sum(counts.values()) + 10 * sum(title_hits.values())
        rows.append((score, str(doc["id"])))
    rows.sort(key=lambda row: (-row[0], row[1]))
    return [session_id for _, session_id in rows[:limit]]


def build_eval_db(documents: list[dict[str, Any]], tmp_dir: Path) -> LocalDatabase:
    root = tmp_dir / "root"
    root.mkdir(parents=True, exist_ok=True)
    index = SessionIndex(root, tmp_dir)
    db = LocalDatabase(tmp_dir / "database", index)
    db.ensure_layout()
    records_by_agent: dict[str, list[dict[str, Any]]] = {}
    for doc in documents:
        agent = str(doc.get("agent") or "dsh")
        session_id = str(doc["id"])
        record = SessionRecord(
            agent=agent,
            canonical_id=session_id,
            title=doc.get("title"),
            workspace=doc.get("workspace"),
            updated_at=doc.get("updatedAt"),
            fidelity="full",
            body_available=True,
        )
        index.put_record(record)
        records_by_agent.setdefault(agent, []).append(record.to_dict())
        directory = db.agent_dir(agent) / "sessions"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{session_id}.json").write_text(json.dumps({
            "agent": agent,
            "canonicalSessionId": session_id,
            "fidelity": "full",
            "cachedAt": doc.get("updatedAt"),
            "events": [{"agent": agent, "type": "message", "text": doc.get("text") or ""}],
        }, ensure_ascii=False), encoding="utf-8")
    for agent, records in records_by_agent.items():
        (db.agent_dir(agent) / "meta.json").write_text(json.dumps({
            "agent": agent,
            "count": len(records),
            "records": records,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    return db


def _metrics(ranks: list[tuple[list[str], list[str]]]) -> dict[str, Any]:
    if not ranks:
        return {"queries": 0, "recall@5": 0.0, "mrr@5": 0.0}
    recall = 0.0
    mrr = 0.0
    for expected, returned in ranks:
        top = returned[:5]
        hits = len(set(expected) & set(top))
        recall += hits / max(len(expected), 1)
        rank = next((index + 1 for index, session_id in enumerate(top)
                     if session_id in expected), None)
        if rank is not None:
            mrr += 1.0 / rank
    return {
        "queries": len(ranks),
        "recall@5": round(recall / len(ranks), 4),
        "mrr@5": round(mrr / len(ranks), 4),
    }


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * fraction))))
    return ordered[index]


def evaluate(db: LocalDatabase, fixture: dict[str, Any], *, mode: str = "new",
             split: str = "all", limit: int = 5) -> dict[str, Any]:
    documents = fixture["documents"]
    queries = [q for q in fixture["queries"]
               if split == "all" or q.get("split") == split]
    details: list[dict[str, Any]] = []
    latencies: list[float] = []
    scored: dict[str, list[tuple[list[str], list[str]]]] = {}
    no_answer: dict[str, int] = {}
    for item in queries:
        query = str(item["query"])
        expected = [str(value) for value in item.get("expected", [])]
        started = time.perf_counter()
        if mode == "legacy":
            returned = legacy_search(documents, query, limit=limit)
        else:
            response = db.search_bodies(query, limit=limit)
            returned = [str(row["sessionId"]) for row in response["results"]]
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        latencies.append(elapsed_ms)
        bucket = str(item.get("split") or "all")
        if expected:
            scored.setdefault(bucket, []).append((expected, returned))
            scored.setdefault("all", []).append((expected, returned))
        else:
            no_answer[bucket] = no_answer.get(bucket, 0) + (1 if returned else 0)
            no_answer["all"] = no_answer.get("all", 0) + (1 if returned else 0)
            no_answer.setdefault(f"{bucket}:total", 0)
            no_answer[f"{bucket}:total"] += 1
            no_answer["all:total"] = no_answer.get("all:total", 0) + 1
        details.append({
            "query": query,
            "type": item.get("type"),
            "split": bucket,
            "expected": expected,
            "returned": returned,
            "latencyMs": round(elapsed_ms, 3),
        })
    summary: dict[str, Any] = {}
    for bucket, pairs in scored.items():
        summary[bucket] = _metrics(pairs)
    for bucket in ("all", "train", "holdout"):
        total = no_answer.get(f"{bucket}:total", 0)
        if total:
            false_positives = no_answer.get(bucket, 0)
            summary.setdefault(bucket, {})
            summary[bucket]["noAnswer"] = {
                "queries": total,
                "falsePositives": false_positives,
                "falsePositiveRate": round(false_positives / total, 4),
            }
    summary["latencyMs"] = {
        "median": round(statistics.median(latencies), 3) if latencies else 0.0,
        "p95": round(_percentile(latencies, 0.95), 3),
    }
    return {"mode": mode, "split": split, "summary": summary, "details": details}


def coverage_report(database_dir: Path) -> dict[str, Any]:
    """Read-only report of metadata records vs searchable cached bodies."""
    database_dir = Path(database_dir)
    agents: dict[str, dict[str, int]] = {}
    for agent in AGENT_IDS:
        records = 0
        meta_path = database_dir / agent / "meta.json"
        if meta_path.is_file():
            try:
                doc = json.loads(meta_path.read_text(encoding="utf-8"))
                records = int(doc.get("count", len(doc.get("records", []))))
            except (OSError, ValueError):
                records = 0
        cached = 0
        events_cached = 0
        non_empty = 0
        directory = database_dir / agent / "sessions"
        if directory.is_dir():
            for path in directory.glob("*.json"):
                cached += 1
                try:
                    doc = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                events = doc.get("events") if isinstance(doc, dict) else None
                if isinstance(events, list) and events:
                    events_cached += 1
                if session_body(events):
                    non_empty += 1
        agents[agent] = {
            "records": records,
            "cachedFiles": cached,
            "eventsCached": events_cached,
            "searchableBodies": non_empty,
            "metadataOnly": max(0, records - non_empty),
        }
    total_records = sum(item["records"] for item in agents.values())
    total_searchable = sum(item["searchableBodies"] for item in agents.values())
    return {
        "database": str(database_dir),
        "agents": agents,
        "totalRecords": total_records,
        "totalSearchableBodies": total_searchable,
        "coverage": round(total_searchable / total_records, 4) if total_records else 0.0,
    }


def api_schema(response: dict[str, Any]) -> dict[str, Any]:
    """Shape snapshot of a search response for compatibility regression checks."""
    result = response.get("results", [{}])[0] if response.get("results") else {}
    return {
        "topLevelKeys": sorted(response.keys()),
        "resultKeys": sorted(result.keys()),
        "resultTypes": {key: type(value).__name__ for key, value in sorted(result.items())},
    }


def evaluate_fixture(fixture_path: Path | None = None, *, mode: str = "new",
                     split: str = "all", limit: int = 5) -> dict[str, Any]:
    fixture = load_fixture(fixture_path)
    with tempfile.TemporaryDirectory() as raw:
        db = build_eval_db(fixture["documents"], Path(raw))
        return evaluate(db, fixture, mode=mode, split=split, limit=limit)


__all__ = [
    "DEFAULT_FIXTURE", "load_fixture", "legacy_search", "build_eval_db",
    "evaluate", "coverage_report", "api_schema", "evaluate_fixture",
]
