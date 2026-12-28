"""Opt-in entity links over one authorized question-local pool.

Pass the selected records through budget_context
before rendering. No model calls, persistent index or cross-question state.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from itertools import combinations, pairwise

from packages.knowledge.chain_rank import _cost
from packages.knowledge.contracts import RetrievedEvidence

_STOP = frozenset(
    "the of for and that are this with was from his her its have has had one also were "
    "which who whom how what where when why there into their been would could they after "
    "before during between these most about over under other named known does did can "
    "than those two all some first such through used while well she out not but".split()
)

_RUN = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])[A-Z]|(?<=[A-Z])[A-Z](?=[a-z])")
_SUFFIX = re.compile(r"\s*\([^()]+\)$")


@dataclass(frozen=True, slots=True, repr=False)
class _Passage:
    key: str
    title: str
    body: str


def linked_subset(
    question: str, records: tuple[RetrievedEvidence, ...], *, cap: int
) -> tuple[RetrievedEvidence, ...]:
    """Prefer the current direct anchor. Never promote a superseded record.

    Inputs have already passed live authorization. Return in upstream relevance
    order so the consumer's full record budget can be checked before admission.
    """
    if len(records) <= 4 or len(question) > 4096:
        return records[:4]
    pool = []
    for index, item in enumerate(records):
        if item.metadata.get("superseded") or item.metadata.get("superseded_by_document_id"):
            if index < 4:
                return records[:4]
            continue
        title = item.metadata.get("document_name")
        if not isinstance(title, str) or not isinstance(item.text, str):
            return records[:4]
        pool.append(_Passage(item.chunk_id, title, item.text))
    if 1 + sum(_cost(p) for p in pool[:4]) > cap:
        return records[:4]
    selected = _choose(question, pool, pool[:4], 4, cap)
    ids = {p.key for p in selected}
    if len(ids) != 4 or records[0].chunk_id not in ids:
        raise ValueError("Inconsistent local evidence selection")
    return tuple(item for item in records if item.chunk_id in ids)


def anchored_subset(
    question: str,
    records: tuple[RetrievedEvidence, ...],
    linked: tuple[RetrievedEvidence, ...],
    *,
    fits: Callable[[tuple[RetrievedEvidence, ...]], bool],
    on_selection: Callable[[int], None] | None = None,
) -> tuple[RetrievedEvidence, ...]:
    """Compare two admitted four-record sets from the same authorized pool."""
    base = records[:4]
    if len(base) != 4 or len(linked) != 4 or linked[0] is not base[0] or linked == base:
        return base
    if len(question) > 4096 or len(records) > 20:
        return base
    eligible = {
        r.chunk_id: r
        for r in records
        if not r.metadata.get("superseded") and not r.metadata.get("superseded_by_document_id")
    }
    if any(eligible.get(r.chunk_id) is not r for r in (*base, *linked)):
        return base
    titles = {k: r.metadata.get("document_name") for k, r in eligible.items()}
    if not all(isinstance(t, str) for t in titles.values()):
        return base
    if sum(len(titles[k]) + len(r.text) for k, r in eligible.items()) > 65536:
        return base

    # Same direct-title rule as the offline adaptive arm. No folded short codes.
    stems = {k: _SUFFIX.sub("", t.strip()) for k, t in titles.items()}
    frequency = Counter(s.casefold() for s in stems.values())

    def mentions(key: str, text: str) -> bool:
        names = [titles[key].strip()]
        if frequency[stems[key].casefold()] == 1:
            names.append(stems[key])
        return any(
            name
            and re.search(
                r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, 0 if len(name) <= 3 else re.I
            )
            for name in names
        )

    original = {r.chunk_id for r in base}
    locked = {r.chunk_id for r in base if r is base[0] or mentions(r.chunk_id, question)}

    def reachable(keys: set[str]) -> set[str]:
        seen = locked.copy()
        pending = list(locked)
        while pending:
            text = eligible[pending.pop()].text
            for key in keys - seen:
                if mentions(key, text):
                    seen.add(key)
                    pending.append(key)
        return seen

    winner, coverage = base, len(reachable(original))
    extras = [r.chunk_id for r in linked if r.chunk_id not in locked]
    for subset in combinations(extras, 4 - len(locked)):
        keys = locked.union(subset)
        if len(keys) != 4:
            continue
        reached = reachable(keys)
        if len(reached) <= coverage or not (keys - original) <= reached:
            continue
        proposal = tuple(r for r in records if r.chunk_id in keys)
        if len(proposal) == 4 and fits(proposal):
            winner, coverage = proposal, len(reached)
    if on_selection is not None and winner is not base:
        # Position bits are scoped to this selection. No query, identifiers or
        # unselected rows travel in the receipt.
        on_selection(sum(1 << i for i, item in enumerate(winner) if item.chunk_id in locked))
    return winner


def _words(text: str, capitals: set[str]) -> list[str]:
    """Split identifiers before folding. Han bigrams also match inside longer runs."""
    if not text.isascii():
        plain = unicodedata.normalize("NFKD", text)
        text = "".join(c for c in plain if not unicodedata.combining(c))
    if not text.islower():
        # Identifier boundaries do not imply proper names.
        text = _CAMEL.sub(lambda m: " " + m[0].lower(), text)
    words = []
    for raw in _RUN.findall(text):
        if "\u3400" <= raw[0] <= "\u9fff":
            words.extend(raw[i : i + 2] for i in range(len(raw) - 1))
            continue
        w = raw.casefold()
        if len(w) > 2 and w not in _STOP:
            words.append(w)
            if raw[0].isupper():
                capitals.add(w)
    return words


def _phrase(needle, haystack):
    return bool(needle) and " " + " ".join(needle) + " " in " " + " ".join(haystack) + " "


def select(question, pool, baseline, *, limit=4, cap=4000):
    """Protect the guarded anchor and search two distinct evidence sets per step."""
    if limit != 4 or cap != 4000:
        raise ValueError("Only the four-record, 4000-byte comparison is defined")
    return _choose(question, pool, baseline, limit, cap)


def select_references(question, pool, baseline, *, limit=4, cap=4000):
    """Research variant: prefer exact typed joins in an already authorized pool."""
    if limit != 4 or cap != 4000:
        raise ValueError("Only the four-record, 4000-byte comparison is defined")
    return _choose(question, pool, baseline, limit, cap, reference_links=True)


def _choose(question, pool, baseline, limit, cap, *, reference_links=False):
    if not 1 <= len(pool) <= 64 or len(question) > 4096:
        raise ValueError("Invalid input bounds")
    members = {id(p) for p in pool}
    base = list(baseline)
    if (
        len(members) != len(pool)
        or len({p.key for p in pool}) != len(pool)
        or len(base) > limit
        or len({id(p) for p in base}) != len(base)
        or any(id(p) not in members for p in base)
        or 1 + sum(_cost(p) for p in base) > cap
    ):
        raise ValueError("Expected admissible direct hits from one unique pool")
    if (
        not base
        or len(pool) <= limit
        or sum(len(p.title) + len(p.body) for p in pool) > 65536
        or len({(p.title, p.body) for p in pool}) != len(pool)
    ):
        return base
    q = _words(question, set())
    if not q and not reference_links:
        return base
    rows = sorted(pool, key=lambda p: (p.title, p.body))
    capitals = [set() for _ in rows]
    heads = [_words(_SUFFIX.sub("", p.title), capitals[i]) for i, p in enumerate(rows)]
    bodies = [_words(p.body, capitals[i]) for i, p in enumerate(rows)]
    titles = list(map(set, heads))
    terms = [set(h + b) for h, b in zip(heads, bodies, strict=True)]
    query = set(q)
    if reference_links:
        from packages.knowledge.reference_keys import references

        refs = references(question, [(p.title, p.body) for p in rows])
        query.update(refs.query)
        for bag, tokens in zip(terms, refs.records, strict=True):
            bag.update(tokens)
    hits = [bag & query for bag in terms]
    if not any(hits):
        return base
    repeated = [{w for w, n in Counter(body).items() if n > 1} for body in bodies]
    pairs = [set(pairwise(h)) | set(pairwise(b)) for h, b in zip(heads, bodies, strict=True)]
    freq = Counter(w for bag in terms for w in bag)
    qp = set(pairwise(q))
    costs = [_cost(p) for p in rows]
    prior = {p.key: w for p, w in zip(base, (10, 4, 2, 2), strict=False)}

    def mass(words):
        return sum(1 + 3 / freq[w] for w in sorted(words))

    relevance = [
        8 * _phrase(heads[i], q)
        + min(6, 3 * len(pairs[i] & qp))
        + min(5, mass(titles[i] & query))
        + 0.2 * mass(hits[i])
        + min(9, 6 * sum(":" in w for w in hits[i])) * int(reference_links)
        + prior.get(p.key, 0)
        - costs[i] / 500
        for i, p in enumerate(rows)
    ]

    @cache
    def edge(i, j):
        rare = {w for w in (terms[i] & terms[j]) - query if freq[w] <= 6 and not w.isnumeric()}
        if not rare:
            return 0, rare
        symbol = {t for t in rare if reference_links and t.startswith(("id:", "file:", "word:"))}
        if symbol:
            # Table keys are stronger than equal header names. Discount an
            # ambiguous key reused by several records.
            hard = any(t.startswith("id:") for t in symbol)
            weight = (15 if hard else 9) * 2 / min(freq[t] for t in symbol)
            return weight, symbol
        proper = rare & capitals[i] & capitals[j]
        shared = proper or rare
        named = bool(shared & (titles[i] | titles[j]))
        pair = any(a in shared or b in shared for a, b in pairs[i] & pairs[j])
        exact = any(
            titles[x] & shared and _phrase(heads[x], bodies[y]) for x, y in ((i, j), (j, i))
        )
        strength = (4 + 3 * named + 4 * pair + 3 * exact + min(2, len(shared) - 1)) * min(
            1, 3 / min(freq[w] for w in shared)
        )
        # In uncased text, corroborate isolated matches by repetition or a phrase.
        if not proper:
            if not (named or pair or shared & (repeated[i] | repeated[j])):
                strength *= 0.25
            if (
                capitals[i]
                and capitals[j]
                and not (pair and exact)
                and not any("\u3400" <= w[0] <= "\u9fff" for w in shared)
            ):
                strength *= 0.1
        return strength, shared

    anchor = next(i for i, p in enumerate(rows) if p is base[0])
    beam = [(0.0, (anchor,), cap - 1 - costs[anchor], hits[anchor], set())]
    for _ in range(limit - 1):
        options = {}
        for total, path, budget, covered, used in beam:
            for i, cost in enumerate(costs):
                if i in path or cost > budget:
                    continue
                first = second = 0
                fresh = set()
                for j in path:
                    strength, shared = edge(min(i, j), max(i, j))
                    if shared <= used:
                        continue
                    if strength > first:
                        second, first, fresh = first, strength, shared
                    elif strength > second:
                        second = strength
                # Repeating a covered query phrase or title can crowd out a bridge.
                score = total + relevance[i] + 2 * mass(hits[i] - covered) - mass(hits[i] & covered)
                score += 1.5 * (first + 0.5 * second)
                if titles[i] and any(titles[i] == titles[j] for j in path):
                    score -= 8
                extended = (*path, i)
                key = frozenset(extended)
                if key not in options or score > options[key][0]:
                    options[key] = (score, extended, budget - cost, covered | hits[i], used | fresh)
        if not options:
            break
        beam = sorted(options.values(), key=lambda item: -item[0])[:2]

    chosen = [rows[i] for i in beam[0][1]]
    if len(chosen) < len(base) or {p.key for p in chosen} == set(prior):
        return base
    return chosen
