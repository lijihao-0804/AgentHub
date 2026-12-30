"""Reusable Multi-Hop Entity-Bridge Retrieval & RAG Smoke Module (zero local-only deps)."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "with",
        "by",
        "from",
        "is",
        "was",
        "are",
        "were",
        "be",
        "been",
        "being",
        "as",
        "or",
        "and",
        "that",
        "this",
        "which",
        "who",
        "whom",
        "whose",
        "what",
        "when",
        "where",
        "why",
        "how",
    }
)


def tokenize(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1 and w not in STOPWORDS]


def score_bm25(
    query_toks: list[str], docs_toks: list[list[str]], k1: float = 1.5, b: float = 0.75
) -> list[float]:
    n = len(docs_toks)
    avgdl = sum(len(d) for d in docs_toks) / max(1, n)
    df = Counter(t for d in docs_toks for t in set(d))
    out = []
    for d in docs_toks:
        tf = Counter(d)
        dl = len(d)
        s = 0.0
        for q in query_toks:
            if q not in tf:
                continue
            idf = math.log((n - df[q] + 0.5) / (df[q] + 0.5) + 1.0)
            f = tf[q]
            s += idf * (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * dl / max(1.0, avgdl)))
        out.append(s)
    return out


def rrf_fuse(rankings: list[list[int]], k: int = 10) -> list[int]:
    agg: dict[int, float] = {}
    for r in rankings:
        for pos, idx in enumerate(r):
            agg[idx] = agg.get(idx, 0.0) + 1.0 / (k + pos + 1)
    return sorted(agg.keys(), key=lambda i: agg[i], reverse=True)


def retrieve_multihop_bridge(question: str, passages: list[dict[str, str]]) -> list[int]:
    """Two-hop entity-bridge retrieval preserving the #1 direct-evidence seed."""
    q_low = question.lower()
    q_toks = tokenize(question)
    docs_toks = [tokenize(p["title"] + " " + p["text"]) for p in passages]
    r_bm25 = sorted(
        range(len(passages)), key=lambda i: score_bm25(q_toks, docs_toks)[i], reverse=True
    )
    title_scores = [
        3.0 + len(p["title"]) / 50.0 if p["title"].lower() in q_low else 0.0 for p in passages
    ]
    r_title = sorted(range(len(passages)), key=lambda i: title_scores[i], reverse=True)
    hop1 = rrf_fuse([r_bm25, r_title], k=10)
    seed0 = hop1[0]
    seed_text = (passages[seed0]["title"] + " " + passages[seed0]["text"]).lower()
    bridge = [0.0] * len(passages)
    for i, p in enumerate(passages):
        if i == seed0:
            bridge[i] = 10.0
        elif p["title"].lower() in seed_text:
            bridge[i] = 8.0
    r_bridge = sorted(range(len(passages)), key=lambda i: bridge[i], reverse=True)
    final = rrf_fuse([r_bridge, r_bridge, hop1], k=6)
    if hop1[0] in final:
        final.remove(hop1[0])
        final.insert(0, hop1[0])
    return final


def run_rag_synthetic_smoke() -> dict[str, Any]:
    """Zero-cost synthetic two-hop bridge retrieval smoke test."""
    passages = [
        {"title": "Distractor One", "text": "Unrelated city and river facts."},
        {"title": "Film Alpha", "text": "Film Alpha was directed by Jane Bridge in 2021."},
        {"title": "Distractor Two", "text": "Another unrelated historical timeline."},
        {"title": "Jane Bridge", "text": "Jane Bridge was born in Zurich, Switzerland."},
    ]
    rank = retrieve_multihop_bridge("Where was the director of Film Alpha born?", passages)
    top2_titles = [passages[i]["title"] for i in rank[:2]]
    ok = {"Film Alpha", "Jane Bridge"} == set(top2_titles)
    if not ok:
        raise RuntimeError(f"Multi-hop bridge smoke failed: top2={top2_titles}")
    return {"status": "RAG_SMOKE_PASS", "top2_titles": top2_titles}
