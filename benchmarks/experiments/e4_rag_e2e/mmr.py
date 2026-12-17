"""Deterministic MMR selection for E4 cached reranked evidence."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

_WORD = re.compile(r"\w+")
R2_RELEVANCE_WEIGHT = 0.5


def mmr_top_k(
    ranked: Sequence[Mapping[str, Any]], *, relevance_weight: float, top_k: int
) -> list[Mapping[str, Any]]:
    """Use per-query min–max rerank relevance and lexical Jaccard redundancy."""
    if not 0 <= relevance_weight <= 1 or top_k < 1:
        raise ValueError("MMR needs a relevance weight in [0, 1] and a positive top_k.")
    if not ranked:
        return []
    scores = [float(record["rerank_score"]) for record in ranked]
    if not all(math.isfinite(score) for score in scores):
        raise ValueError("MMR requires finite rerank scores.")
    minimum, maximum = min(scores), max(scores)
    scale = maximum - minimum
    relevance = [(score - minimum) / scale if scale else 1.0 for score in scores]
    words = [set(_WORD.findall(str(record["body"]).casefold())) for record in ranked]
    remaining = list(range(len(ranked)))
    redundancy = [0.0] * len(ranked)
    selected: list[int] = []
    while remaining and len(selected) < top_k:
        best = max(
            remaining,
            key=lambda i: relevance_weight * relevance[i] - (1 - relevance_weight) * redundancy[i],
        )
        selected.append(best)
        remaining.remove(best)
        for index in remaining:
            union = words[best] | words[index]
            if union:
                similarity = len(words[best] & words[index]) / len(union)
                redundancy[index] = max(redundancy[index], similarity)
    return [ranked[index] for index in selected]
