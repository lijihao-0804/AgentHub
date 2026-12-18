"""Frozen, opt-in retrieval policies. Operates only on authorized candidates."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from hashlib import sha256
from itertools import combinations

from packages.core.canonical.json_hash import canonical_json_hash
from packages.knowledge.contracts import RerankCandidate, Reranker, RetrievedEvidence

MULTIHOP_SELECTORS = frozenset({"adaptive_complementary", "per_hop_rerank"})
MODEL_EVIDENCE_SELECTORS = MULTIHOP_SELECTORS | {"complementary_v1"}
_WORDS = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    (
        "a an and are as at be been being but by can could did do does for from had has have "
        "he her here hers him his how i if in into is it its may might must of on or our ours "
        "she should than that the their theirs them then there these they this those through "
        "to us was we were what when where which who whom whose why will with would you your yours"
    ).split()
)


def retrieval_features(question: str, ranked: Sequence[RetrievedEvidence]) -> tuple[float, ...]:
    scores = [item.rerank_score for item in ranked[:12]]
    if len(scores) < 12 or any(score is None or not math.isfinite(score) for score in scores):
        raise ValueError("adaptive routing requires twelve finite rerank scores")
    top = ranked[:5]
    tokens = [_WORDS.findall(item.text.casefold()) for item in top]
    terms = {
        term
        for term in _WORDS.findall(question.casefold())
        if term not in _STOP and (len(term) > 1 or term.isdigit())
    }
    visible = set().union(*map(set, tokens))
    bigrams = [set(zip(words, words[1:], strict=False)) for words in tokens]
    overlaps = [len(a & b) / len(a | b) if a or b else 0.0 for a, b in combinations(bigrams, 2)]
    return (
        sum(scores[:5]) / 5,
        len({item.document_id for item in top}),
        scores[0] - scores[4],
        scores[4] - scores[11],
        len(terms & visible) / len(terms) if terms else 0.0,
        sum(overlaps) / len(overlaps),
    )


def should_select(question: str, ranked: Sequence[RetrievedEvidence]) -> bool:
    """Apply the fixed R4.1 rule calibrated against Qwen3-Reranker-0.6B scores."""
    similarity, docs, gap_1_5, gap_5_12, coverage, duplication = retrieval_features(
        question, ranked
    )
    conditions = (
        (similarity <= 0.8734375000000001, 0.023493230435284063),
        (docs <= 4.5, 0.015524951047340863),
        (gap_1_5 >= 8.12109375, 0.026519856873826964),
        (gap_5_12 <= 3.29296875, 0.04768845999263749),
        (coverage >= 0.4083333333333333, 0.0063567611884217945),
        (duplication <= 0.0884951790454015, 0.010465095287502904),
    )
    return sum(weight for matched, weight in conditions if matched) >= 0.08518172086811142


def parse_subquestions(output: str) -> tuple[str, ...]:
    value = json.loads(output)
    if (
        not isinstance(value, list)
        or not 2 <= len(value) <= 4
        or any(not isinstance(item, str) or not 1 <= len(item.strip()) <= 500 for item in value)
        or len({item.strip().casefold() for item in value}) != len(value)
    ):
        raise ValueError("expected two to four distinct subquestions")
    return tuple(item.strip() for item in value)


def round_robin_rerank(
    reranker: Reranker,
    questions: Sequence[str],
    pool: tuple[RetrievedEvidence, ...],
    *,
    limit: int,
) -> tuple[RetrievedEvidence, ...]:
    candidates = tuple(RerankCandidate(item.chunk_id, item.text) for item in pool)
    rankings = []
    for question in questions:
        scores = reranker.rerank(question, candidates)
        if len(scores) != len(pool) or any(not math.isfinite(score) for score in scores):
            raise ValueError("reranker returned invalid scores")
        rankings.append(sorted(range(len(pool)), key=lambda i: (-scores[i], i))[:3])
    seen: set[int] = set()
    selected = []
    for position in zip(*rankings, strict=True):
        for index in position:
            if index not in seen:
                seen.add(index)
                selected.append(pool[index])
                if len(selected) == limit:
                    return tuple(selected)
    return tuple(selected)


def context_receipt(records: Sequence[dict]) -> dict:
    """Hash the exact ordered tool context records without persisting plaintext in a trace."""
    return {
        "selected_passages": [
            {
                "chunk_id": row["chunk_id"],
                "body_sha256": sha256(row["snippet"].encode()).hexdigest(),
            }
            for row in records
        ],
        "final_prompt_context_hash": canonical_json_hash(list(records)),
    }
