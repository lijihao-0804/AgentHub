"""Opt-in, English question-local retrieval with protected direct evidence.

Call select(question, pool, guarded) on the authorized pool only. This function
does not rank a corpus, load a model, format a prompt or consult any labels.
The caller must still apply budget_context before sending the resulting records.
"""

from __future__ import annotations

import re
from collections import Counter
from itertools import pairwise

from benchmarks.public_rag.night_reader_linked import _words
from packages.knowledge.chain_rank import _cost

_CAPITAL = re.compile(r"\b[A-Z][a-zA-Z-]{2,}")
_SUFFIX = re.compile(r"\s*\([^()]+\)$")


def _phrase(needle, haystack):
    return bool(needle) and " " + " ".join(needle) + " " in " " + " ".join(haystack) + " "


def select(question, pool, baseline, *, limit=4, cap=4000):
    """Protect the first guarded hit and preserve the input on uncertain cases."""
    if limit != 4 or cap != 4000:
        raise ValueError("Only the four-record, 4000-byte comparison is defined")
    if not 1 <= len(pool) <= 64 or len(question) > 4096:
        raise ValueError("Invalid input bounds")
    members = {id(p) for p in pool}
    if (
        len(members) != len(pool)
        or len({p.key for p in pool}) != len(pool)
        or len(baseline) > limit
        or len({id(p) for p in baseline}) != len(baseline)
        or any(id(p) not in members for p in baseline)
        or 1 + sum(_cost(p) for p in baseline) > cap
    ):
        raise ValueError("Expected admissible direct hits from one unique pool")
    base = list(baseline)
    if (
        not base
        or len(pool) <= limit
        or len({(p.title, p.body) for p in pool}) != len(pool)
        or sum(len(p.title) + len(p.body) for p in pool) > 65536
        or not re.search(r"[a-zA-Z]{3}", question)
    ):
        return base
    q = _words(question)
    if not q:
        return base
    rows = sorted(pool, key=lambda p: (p.title, p.body))
    heads = [_words(_SUFFIX.sub("", p.title)) for p in rows]
    bodies = [_words(p.body) for p in rows]
    titles = list(map(set, heads))
    terms = [set(h + b) for h, b in zip(heads, bodies, strict=True)]
    pairs = [set(pairwise(h)) | set(pairwise(b)) for h, b in zip(heads, bodies, strict=True)]
    names = [set(_words(" ".join(_CAPITAL.findall(p.body + " " + p.title)))) for p in rows]
    freq = Counter(w for bag in terms for w in bag)
    query = set(q)
    qp = set(pairwise(q))
    hits = [bag & query for bag in terms]
    costs = [_cost(p) for p in rows]
    prior = {p.key: w for p, w in zip(base, (10, 4, 2, 2), strict=False)}

    def mass(words):
        return sum(1 + 3 / freq[w] for w in sorted(words))

    rel = [
        8 * _phrase(heads[i], q)
        + min(6, 3 * len(pairs[i] & qp))
        + min(5, mass(titles[i] & query))
        + 0.2 * mass(hits[i])
        + prior.get(p.key, 0)
        for i, p in enumerate(rows)
    ]
    chosen = [rows.index(base[0])]
    budget = cap - 1 - costs[chosen[0]]
    covered = set(hits[chosen[0]])
    used = set()
    for _ in range(limit - 1):
        best = -1
        winner = None
        consume = set()
        for i, cost in enumerate(costs):
            if i in chosen or cost > budget:
                continue
            strongest = runner_up = 0
            fresh = set()
            for j in chosen:
                shared = {
                    w
                    for w in (names[i] & names[j]) - query
                    if 0 < freq[w] <= 6 and not w.isnumeric()
                }
                shared.intersection_update(terms[i], terms[j])
                if not shared or shared <= used:
                    continue
                named = bool(shared & (titles[i] | titles[j]))
                pair = any(a in shared or b in shared for a, b in pairs[i] & pairs[j])
                exact = any(
                    titles[x] & shared and _phrase(heads[x], bodies[y]) for x, y in ((i, j), (j, i))
                )
                # A single frequent capitalized token alone is a weak bridge.
                strength = (4 + 3 * named + 4 * pair + 3 * exact + min(2, len(shared) - 1)) * min(
                    1, 3 / min(freq[w] for w in shared)
                )
                if strength > strongest:
                    runner_up, strongest, fresh = strongest, strength, shared
                elif strength > runner_up:
                    runner_up = strength
            score = rel[i] + 2 * mass(hits[i] - covered) + 1.5 * (strongest + 0.5 * runner_up)
            if score > best:
                best, winner, consume = score, i, fresh
        if winner is None:
            break
        chosen.append(winner)
        budget -= costs[winner]
        used.update(consume)
        covered.update(hits[winner])
    if len(chosen) < len(base) or {rows[i].key for i in chosen} == set(prior):
        return base
    return [rows[i] for i in chosen]
