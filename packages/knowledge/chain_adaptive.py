"""Keep direct evidence when a path cannot justify displacing it.

This bounded ranker operates on only one authorized pool. It has no fallback
store, model, corpus labels, score keyed by dataset, or cross-query cache.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from packages.knowledge.chain_han import _Frozen, _title, rank_han
from packages.knowledge.chain_rank import (
    _HAN,
    LexicalIndex,
    PassageText,
    _cost,
    _mentions,
    _normalize,
    _terms,
    rank_chains,
)


@dataclass(frozen=True, slots=True)
class Selection[P: PassageText]:
    items: tuple[P, ...]
    route: str
    anchors: int


def _admit[P: PassageText](order: Sequence[P], limit: int, budget: int) -> tuple[P, ...]:
    result = []
    seen = set()
    for p in order:
        if len(result) == limit:
            break
        signature = p.title, p.body
        if signature in seen:
            continue
        cost = _cost(p)
        if cost <= budget - 1:
            budget -= cost
            result.append(p)
            seen.add(signature)
    return tuple(result)


def _has_bridge(query, anchors, pool):
    """Require a specific local cross-reference, or shared rare non-query terms."""
    titles = [_title(p.title) for p in pool]
    bodies = [_normalize(p.body) for p in pool]
    terms = [_terms(t) for t in bodies]
    df = Counter(t for bag in terms for t in bag)
    targets = _terms(query)
    for i in anchors:
        rare = {t for t in terms[i] if df[t] == 2 and t not in targets and not t.isnumeric()}
        for j in range(len(pool)):
            if j == i or titles[i] == titles[j] or bodies[i] == bodies[j]:
                continue
            if _mentions(titles[j], bodies[i]) or _mentions(titles[i], bodies[j]):
                return True
            if len(rare & terms[j]) >= 2:
                return True
    return False


def select_adaptive[P: PassageText](
    question: str,
    index: LexicalIndex[P],
    *,
    limit: int = 4,
    max_hops: int = 4,
    max_bytes: int = 4000,
) -> Selection[P]:
    """Use the same serialized list budget for direct and expanded paths."""
    if (
        any(type(v) is not int for v in (limit, max_hops, max_bytes))
        or not 1 <= limit <= 64
        or not 1 <= max_hops <= 8
        or not 2 <= max_bytes <= 65536
        or not isinstance(question, str)
        or len(question) > 4096
        or not 1 <= len(index.lookup) <= 64
    ):
        raise ValueError("Invalid adaptive bounds")
    pool = tuple(index.lookup.values())
    if any(len(p.title) + len(p.body) > 65536 for p in pool):
        raise ValueError("Oversized adaptive passage")
    members = {id(item): i for i, item in enumerate(pool)}
    if len(members) != len(pool):
        raise ValueError("Duplicate pool identity")
    raw = tuple(index.rank(question))
    if (
        len(raw) > len(pool)
        or len(set(map(id, raw))) != len(raw)
        or any(id(p) not in members for p in raw)
    ):
        raise ValueError("Untrusted direct order")
    base = _admit(raw[:limit], limit, max_bytes)
    if not base or max_hops < 2 or limit < 2:
        return Selection(base, "direct", len(base))
    # If the direct window is already byte-bound, keep all deliveries.
    # Repacking a long excerpt into a path frequently trades away its anchor.
    if len(base) < min(len(raw), limit) or len({(p.title, p.body) for p in pool}) != len(pool):
        return Selection(base, "capacity", len(base))
    query = _normalize(question)
    question_form = bool(re.search(r"[?？]", question))
    if not question_form and not any(_mentions(_title(p.title), query) for p in base):
        return Selection(base, "statement", len(base))
    if not _has_bridge(query, [members[id(p)] for p in base], pool):
        return Selection(base, "unlinked", len(base))
    local = _Frozen({str(i): p for i, p in enumerate(pool)}, raw)
    rank = rank_han if _HAN.search(query) else rank_chains
    proposed = rank(question, local, limit=limit, max_hops=max_hops, max_bytes=max_bytes)
    # Keep the best direct hit and headings actually named by the query.
    # Re-admit whole passages. Neither a shared word nor path membership
    # grants permission to exceed the same final budget.
    anchors = (base[0], *(p for p in base[1:] if _mentions(_title(p.title), query)))
    selected = _admit((*anchors, *proposed, *base), limit, max_bytes)
    return Selection(selected, "expand", len(anchors))


def rank_adaptive[P: PassageText](
    question: str,
    index: LexicalIndex[P],
    *,
    limit: int = 4,
    max_hops: int = 4,
    max_bytes: int = 4000,
) -> list[P]:
    return list(
        select_adaptive(question, index, limit=limit, max_hops=max_hops, max_bytes=max_bytes).items
    )
