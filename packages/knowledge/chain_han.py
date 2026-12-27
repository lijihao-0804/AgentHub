"""Opt-in Han multi-hop experiment on one already authorized, in-memory pool.

The caller owns authorization and final prompt admission. No retrieval, hydration
or alternative source is available here. No product selector registers this arm.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from packages.knowledge.chain_rank import (
    _HAN,
    LexicalIndex,
    PassageText,
    _cost,
    _han_anchors,
    _mentions,
    _normalize,
    _terms,
    rank_chains,
)


@dataclass(frozen=True)
class _Frozen[P: PassageText]:
    lookup: dict[str, P]
    hits: tuple[P, ...]

    def rank(self, question: str) -> tuple[P, ...]:
        return self.hits


def _title(text: str) -> str:
    # A trailing disambiguator is seldom repeated in running text.
    short = re.sub(r"\s*[(（][^()（）]{1,32}[)）]\s*$", "", text)
    return _normalize(short or text)


def rank_han[P: PassageText](
    question: str,
    index: LexicalIndex[P],
    limit: int = 4,
    max_hops: int = 4,
    max_bytes: int = 4000,
) -> list[P]:
    """Keep independent anchors and compete for the remaining slots one hop at a time.

    The sole rank call must be the caller's local lexical ranking. Its scores
    cannot introduce passages. Budget uses the original fixed-width JSON aliases.
    """
    if (
        any(type(v) is not int for v in (limit, max_hops, max_bytes))
        or not 1 <= limit <= 64
        or not 1 <= max_hops <= 8
        or not 2 <= max_bytes <= 65536
        or len(question) > 4096
        or not 1 <= len(index.lookup) <= 64
    ):
        raise ValueError("Invalid chain bounds")
    pool = tuple(index.lookup.values())
    if any(len(p.title) + len(p.body) > 65536 for p in pool):
        raise ValueError("Oversized passage")
    pool = tuple(sorted(pool, key=lambda p: (p.title, p.body)))
    positions = {(p.title, p.body): i for i, p in enumerate(pool)}
    if len(positions) != len(pool):
        raise ValueError("Ambiguous duplicate passage")
    raw = index.rank(question)
    if len(raw) > len(pool):
        raise ValueError("Too many lexical hits")
    lexical: dict[int, int] = {}
    for p in raw:
        node = positions.get((p.title, p.body))
        if node is None or node in lexical:
            raise ValueError("Foreign or duplicate lexical hit")
        lexical[node] = len(lexical)

    # Preserve the original path model as a bounded prior, not a block that
    # can consume all slots before another query anchor is considered.
    local = _Frozen({str(i): p for i, p in enumerate(pool)}, tuple(pool[i] for i in lexical))
    prior = rank_chains(question, local, limit=limit, max_hops=max_hops, max_bytes=max_bytes)
    query = _normalize(question)
    if not _HAN.search(query):
        return prior
    prior_rank = {positions[p.title, p.body]: n for n, p in enumerate(prior)}
    nodes = range(len(pool))
    titles = [_title(p.title) for p in pool]
    bodies = [_normalize(p.body) for p in pool]
    if not lexical:
        lexical = {i: n for n, i in enumerate(_han_anchors(query, titles, bodies))}
    words = [_terms(titles[i] + " " + bodies[i]) for i in nodes]
    body_words = [_terms(b) for b in bodies]
    # Count co-occurrence only where it is used. An entity's own heading
    # must not invalidate a bridge between two other records' bodies.
    df = Counter(w for doc in body_words for w in doc)
    targets = _terms(query)
    # A two-character name has exactly one bigram. Allow that bridge only
    # with independent query overlap on its destination, never from a title shared
    # by every section of a document.
    rare = {w for w, n in df.items() if n == 2 and _HAN.fullmatch(w) and w not in targets}
    bridges = [doc & rare for doc in body_words]
    references = [
        {j for j in nodes if titles[i] != titles[j] and _mentions(titles[j], bodies[i])}
        for i in nodes
    ]
    mentioned = {i for i in nodes if _mentions(titles[i], query)}
    roots = {
        i
        for i in mentioned
        if not any(
            titles[i] != titles[j] and (_mentions(titles[i], titles[j]) or i in references[j])
            for j in mentioned
        )
    }
    # A heading that repeats only the tail of the question may be a
    # requested attribute. A query prefix inside a section can be the subject.
    lead = re.match(r"[\u3400-\u9fff]{3}", query)
    starts = {i for i in nodes if lead and lead[0] in bodies[i]}
    costs = [_cost(p) for p in pool]
    selected: dict[int, int] = {}
    covered: set[str] = set()
    used = 1
    while len(selected) < limit:
        best = 0.0
        choice = None
        for i in nodes:
            if i in selected or used + costs[i] > max_bytes:
                continue
            if any(bodies[i] and bodies[i] == bodies[j] for j in selected):
                continue
            relevance = 1 / (1 + lexical[i]) if i in lexical else 0.0
            novel = len((words[i] & targets) - covered)
            depth = 1
            score = relevance
            if i in roots and not any(titles[i] == titles[j] for j in selected):
                if not starts or not query.endswith(titles[i]):
                    score += 2 + min(len(titles[i]), 8) / 8
            if i in starts and not selected and not any(query.startswith(titles[j]) for j in roots):
                score += 1.25
            for j, level in selected.items():
                if level >= max_hops:
                    continue
                shared = bridges[i] & bridges[j]
                if i in references[j]:
                    edge = 1.15 if i not in mentioned else 0.45
                elif shared and (novel or len(shared) >= 2):
                    edge = 0.85
                elif j in references[i] and (words[i] & targets) - _terms(titles[j]):
                    edge = 0.55
                else:
                    continue
                # Only the link weakens with depth. Query evidence at the
                # destination is direct evidence even on a late hop.
                gain = edge / level + 0.45 * min(novel, 2) + 0.65 * relevance
                if gain > score:
                    score, depth = gain, level + 1
            if not score:
                continue
            if len({titles[j] for j in references[i] & roots if j in selected}) >= 2:
                score *= 0.5
            if i in prior_rank:
                score += 0.12 / (1 + prior_rank[i])
            if score > best:
                best, choice = score, (i, depth)
        if choice is None:
            break
        node, depth = choice
        selected[node] = depth
        covered.update(words[node])
        used += costs[node]
    return [pool[i] for i in selected]
