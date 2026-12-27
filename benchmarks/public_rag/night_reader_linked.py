"""Bounded lexical evidence selection over the caller's single local pool."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from itertools import pairwise

from packages.knowledge.chain_rank import _cost, _mentions, _normalize

_STOP = frozenset(
    "the of for and that are this with was from his her its have has had one also were "
    "which who whom how what where when why there into their been would could they after "
    "before during between these most about over under other named known does did can "
    "than those two all some first such through used while well she out not but".split()
)


def _words(text: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", text)
    folded = _normalize("".join(c for c in plain if not unicodedata.combining(c)))
    return [w for w in folded.split() if len(w) > 2 and w not in _STOP]


def select(question, pool, baseline, *, limit=4, cap=4000):
    """Greedy coverage with a fresh entity link to any prior slot, not just the last."""
    if not baseline or len(pool) <= limit or len(pool) > 64:
        return baseline
    rows = sorted(pool, key=lambda p: (p.title, p.body))
    if len({(p.title, p.body) for p in rows}) != len(rows):
        return baseline
    q = _words(question)
    targets = set(q)
    if not targets:
        return baseline
    heads = [_words(re.sub(r"\s*\([^()]+\)$", "", p.title)) for p in rows]
    bodies = [_words(p.body) for p in rows]
    terms = [set(h + b) for h, b in zip(heads, bodies, strict=True)]
    titles = [set(h) for h in heads]
    phrases = [set(pairwise(h)) | set(pairwise(b)) for h, b in zip(heads, bodies, strict=True)]
    q_pairs = set(pairwise(q))
    df = Counter(t for bag in terms for t in bag)
    weights = {w: 1.0 + 3.0 / n for w, n in df.items()}

    def mass(words):
        return sum(weights[w] for w in sorted(words))

    anchors = [bool(h) and _mentions(" ".join(h), " ".join(q)) for h in heads]
    hits = [bag & targets for bag in terms]
    costs = [_cost(p) for p in rows]
    prior = {p.key: weight for p, weight in zip(baseline, [5, 2, 1, 1], strict=False)}
    relevance = [
        8 * anchors[i]
        + min(6, 3 * len(phrases[i] & q_pairs))
        + min(5, mass(titles[i] & targets))
        + 0.2 * mass(hits[i])
        + prior.get(p.key, 0)
        for i, p in enumerate(rows)
    ]
    chosen = []
    covered = set()
    consumed = set()
    remaining = cap - 1
    for _ in range(limit):
        best = -1
        winner = None
        for i, bag in enumerate(terms):
            if i in chosen or costs[i] > remaining:
                continue
            link = 0
            for j in chosen:
                shared = (terms[j] & bag) - targets - consumed
                rare = {w for w in shared if df[w] <= 5 and not w.isnumeric()}
                if not rare:
                    continue
                named = rare & (titles[i] | titles[j])
                pair = any(a in rare or b in rare for a, b in phrases[i] & phrases[j])
                strength = min(3, mass(rare)) + 4 * bool(named) + 5 * pair
                link = max(link, strength)
            score = relevance[i] + mass(hits[i] - covered) + 1.5 * link
            if score > best:
                best, winner = score, i
        if winner is None:
            break
        consumed.update(terms[winner] & covered)
        covered.update(terms[winner])
        chosen.append(winner)
        remaining -= costs[winner]
    if len(chosen) < len(baseline) or {rows[i].key for i in chosen} == set(prior):
        return baseline
    return [rows[i] for i in chosen]
