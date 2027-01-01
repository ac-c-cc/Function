"""Pure query tokenisation and multi-channel ranking for session search.

Stdlib only so it can be tested and reused independently of the database.
Design follows the retrieval lessons from ``dsh-recall-rebuild``:

- Latin words + CJK 2-grams (stopwords removed) instead of whitespace terms.
- Several independent channels (strict, relaxed, CJK coverage, single-char,
  title/workspace, char n-gram overlap) fused with Reciprocal Rank Fusion.
- Mild length normalisation and 30-day half-life time decay.

Channels add evidence; a document needs at least one matched Latin word or
CJK bigram token before character-coverage channels may rank it.

The legacy whitespace ``terms`` / ``matches`` / ``score`` fields stay
untouched in ``LocalDatabase.search_bodies``; the new ranking is additive.
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Iterable

SEARCH_VERSION = 2
RRF_K = 60
MAX_QUERY_TOKENS = 64

CHANNEL_WEIGHTS: dict[str, float] = {
    "strict": 1.0,
    "relaxed": 0.8,
    "like": 1.0,
    "single": 0.6,
    "title": 1.0,
    "ngram": 0.7,
}

LATIN_RE = re.compile(r"[a-z0-9_]+")
CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")

LATIN_STOP = frozenset({
    "the", "a", "an", "to", "of", "and", "or", "in", "on", "for", "is",
    "are", "it", "this", "that", "with", "how", "what", "why", "can", "do",
    "does", "be", "by", "as", "at", "from", "was", "were", "will", "please",
})

CJK_STOP_BIGRAMS = frozenset({
    "什么", "怎么", "这个", "那个", "可以", "我们", "你们", "他们", "一下",
    "现在", "就是", "不是", "没有", "还是", "因为", "所以", "如果", "然后",
    "但是", "已经", "需要", "进行", "一个", "以及", "或者", "关于", "对于",
    "通过", "使用", "问题", "方案", "如何", "是否", "依据",
    "好的", "继续", "谢谢", "嗯嗯", "好呀", "行吧", "是的", "没错",
})

# High-frequency single CJK characters are excluded from the single-char
# coverage channel so common particles cannot manufacture a match.
CJK_STOP_CHARS = frozenset("的了是在和与及或也就都而及其这那有我你他她它们个之把被让给对从到为以于上中下里")


def normalise(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value)).lower()


def tokenize_query(query: str) -> list[str]:
    """Latin words + CJK 2-grams, stopwords removed, order preserved."""
    text = normalise(query)
    tokens: list[str] = []
    seen: set[str] = set()

    def add(token: str) -> None:
        if token and token not in seen and len(tokens) < MAX_QUERY_TOKENS:
            seen.add(token)
            tokens.append(token)

    for word in LATIN_RE.findall(text):
        if len(word) < 2 or word in LATIN_STOP:
            continue
        add(word)
    for run in CJK_RUN_RE.findall(text):
        if len(run) == 1:
            if run not in CJK_STOP_CHARS:
                add(run)
            continue
        for index in range(len(run) - 1):
            bigram = run[index:index + 2]
            if bigram in CJK_STOP_BIGRAMS:
                continue
            add(bigram)
    return tokens


def query_cjk_chars(query: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for char in CJK_CHAR_RE.findall(normalise(query)):
        if char not in seen:
            seen.add(char)
            out.append(char)
    return out


def _is_latin_token(token: str) -> bool:
    return bool(LATIN_RE.fullmatch(token))


def _count_token(token: str, text: str) -> int:
    """Substring count for CJK bigrams, word-boundary count for Latin tokens.

    Word boundaries stop ``term`` from matching inside ``deterministic``
    (a real false positive found by the no-answer eval fixture).
    """
    if not _is_latin_token(token):
        return text.count(token)
    count = 0
    start = 0
    size = len(text)
    length = len(token)
    while True:
        pos = text.find(token, start)
        if pos < 0:
            return count
        before = text[pos - 1] if pos > 0 else ""
        after = text[pos + length] if pos + length < size else ""
        if not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_"):
            count += 1
        start = pos + 1


def parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def length_factor(length: int) -> float:
    """Long bodies are mildly discounted, never below 0.4."""
    return max(0.4, min(1.0, math.sqrt(120.0 / max(length, 1))))


def time_factor(updated_at: Any, now: datetime | None = None) -> float:
    """30-day half-life decay with a 0.5 floor; missing dates stay neutral."""
    parsed = parse_iso(updated_at)
    if parsed is None:
        return 1.0
    reference = now or datetime.now(timezone.utc)
    age_days = max(0.0, (reference - parsed).total_seconds() / 86400.0)
    return max(0.5, 0.5 ** (age_days / 30.0))


def rank_documents(query: str, documents: Iterable[dict[str, Any]], *,
                   now: datetime | None = None,
                   token_df: dict[str, int] | None = None,
                   corpus_size: int | None = None) -> list[dict[str, Any]]:
    """Rank documents (``key/body/title/workspace/updatedAt``) for ``query``.

    Returns rows sorted by final RRF score. Each row contains ``key``,
    ``rankScore``, ``channels`` (rank/score/contribution per channel) and
    ``ranking`` (same data sorted by contribution). ``doc`` is the original
    document dict for the caller's snippets/legacy fields.
    """
    tokens = tokenize_query(query)
    if not tokens:
        return []
    docs = list(documents)
    supplied_df = token_df is not None
    df_counts: dict[str, int] = (
        {token: int(token_df.get(token, 0)) for token in tokens}
        if supplied_df else {token: 0 for token in tokens}
    )
    cjk_chars = query_cjk_chars(query)
    single_chars = [char for char in cjk_chars if char not in CJK_STOP_CHARS]
    token_weights = {
        token: (0.4 if len(token) == 1 and CJK_CHAR_RE.match(token) else 1.0)
        for token in tokens
    }
    total_weight = sum(token_weights.values())

    channel_rows: dict[str, list[tuple[float, Any]]] = {name: [] for name in CHANNEL_WEIGHTS}
    entries: dict[Any, dict[str, Any]] = {}

    for doc in docs:
        body = doc.get("body") or ""
        if not isinstance(body, str) or not body:
            continue
        low = body.lower()
        title = doc.get("title") or ""
        workspace = doc.get("workspace") or ""
        meta_low = (str(title) + "\n" + str(workspace)).lower()
        body_hits = {token: _count_token(token, low) for token in tokens}
        meta_hits = {token: _count_token(token, meta_low) for token in tokens}
        total_hits = {token: body_hits[token] + meta_hits[token] for token in tokens}
        matched = [token for token in tokens if total_hits[token] > 0]
        if not supplied_df:
            for token in matched:
                df_counts[token] += 1
        # A channel may rank only documents with at least one actual query
        # token (Latin word or CJK bigram). Character-coverage channels are
        # supporting evidence, never sufficient on their own: otherwise any
        # document sharing a few common CJK characters becomes a "hit", and
        # the token-based FTS5 candidate stage can never agree with the full
        # JSON scan.
        if not matched:
            continue
        key = doc["key"]
        entry = entries.get(key)
        if entry is None:
            entry = {"key": key, "doc": doc, "channels": {}, "matched": matched}
            entries[key] = entry

        if matched and len(matched) == len(tokens):
            score = float(sum(total_hits.values()))
            channel_rows["strict"].append((score, key))

        if tokens:
            coverage = len(matched) / len(tokens)
            if coverage >= 0.34:
                hits = sum(min(total_hits[token], 10) for token in matched)
                channel_rows["relaxed"].append((coverage * 2.0 + min(hits, 20) / 100.0, key))

        if cjk_chars:
            text_all = low + "\n" + meta_low
            present = sum(1 for char in cjk_chars if char in text_all)
            char_coverage = present / len(cjk_chars)
            if len(cjk_chars) >= 2 and char_coverage >= 0.5:
                char_hits = sum(text_all.count(char) for char in cjk_chars)
                channel_rows["like"].append((char_coverage * 2.0 + min(char_hits, 50) / 100.0, key))
            if len(single_chars) >= 2:
                single_present = sum(1 for char in single_chars if char in text_all)
                single_coverage = single_present / len(single_chars)
                if single_coverage >= 0.8:
                    channel_rows["single"].append((single_coverage, key))

        meta_total = sum(meta_hits.values())
        if meta_total > 0:
            channel_rows["title"].append((float(meta_total), key))

        if matched and total_weight > 0:
            matched_weight = sum(token_weights[token] for token in matched)
            ratio = matched_weight / total_weight
            if ratio >= 0.25:
                hits = sum(min(total_hits[token], 10) for token in matched)
                channel_rows["ngram"].append((ratio + min(hits, 20) / 200.0, key))

    # 25% was too aggressive: a legitimate topical query whose words are all
    # moderately common (e.g. "bridge recall plugin" at DF 26/28/54 out of 85)
    # found no informative token and was suppressed entirely. 35% restores those
    # cohesive queries; recall._relevance_confidence additionally keeps a
    # fully matching multi-token query usable at medium confidence even if all
    # its terms later grow past this absolute line (R7). "依据" is treated as a
    # generic wrapper token so "memory 依据" reduces to the single common token
    # "memory" and is still suppressed rather than opened up by that fallback.
    corpus_n = max(1, int(corpus_size or len(docs)))
    informative_limit = max(2, int(corpus_n * 0.35))

    for name, rows in channel_rows.items():
        if not rows:
            continue
        rows.sort(key=lambda item: (-item[0], repr(item[1])))
        weight = CHANNEL_WEIGHTS[name]
        for rank, (score, key) in enumerate(rows):
            entries[key]["channels"][name] = {
                "rank": rank,
                "score": round(score, 4),
                "contribution": round(weight / (RRF_K + rank + 1), 6),
            }

    ranked: list[dict[str, Any]] = []
    for entry in entries.values():
        channels = entry["channels"]
        if not channels:
            continue
        rrf = sum(info["contribution"] for info in channels.values())
        doc = entry["doc"]
        length = len(doc.get("body") or "")
        lf = length_factor(length)
        tf = time_factor(doc.get("updatedAt"), now)
        ranking = sorted(
            ({"channel": name, **info} for name, info in channels.items()),
            key=lambda item: (-item["contribution"], item["channel"]),
        )
        matched = list(entry.get("matched") or [])
        ranked.append({
            "key": entry["key"],
            "doc": doc,
            "rankScore": round(rrf * lf * tf, 6),
            "channels": channels,
            "ranking": ranking,
            "lengthFactor": round(lf, 4),
            "timeFactor": round(tf, 4),
            "matchedTokens": matched,
            "informativeMatchedTokens": [
                token for token in matched
                if df_counts.get(token, 0) <= informative_limit
            ],
            "queryTokenCount": len(tokens),
        })
    ranked.sort(key=lambda row: (-row["rankScore"], repr(row["key"])))
    return ranked


__all__ = [
    "SEARCH_VERSION", "RRF_K", "CHANNEL_WEIGHTS",
    "tokenize_query", "query_cjk_chars", "parse_iso",
    "length_factor", "time_factor", "rank_documents",
]
