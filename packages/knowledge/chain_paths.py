"""Local, opt-in path proposals. Authorization and byte admission belong to the caller."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from packages.knowledge.chain_rank import _HAN, PassageText, _mentions, _normalize, _terms

_FANOUT = 6
_CODE = re.compile(r"\b[a-z]+ ?[0-9]+[a-z]*\b")
_WORD = re.compile(r"[a-z]{3,}")
_COMMON = frozenset(
    "的是 没有 用了 之前 the and for from was were with that this its his her had".split()
)


def _features(text: str) -> set[str]:
    # Keep identifiers intact across punctuation. A single common digit or
    # the alphabetic prefix of a serial number is not itself a connection.
    words = {w for w in _terms(text) if _HAN.fullmatch(w) or _WORD.fullmatch(w)}
    words.update(m[0].replace(" ", "") for m in _CODE.finditer(text))
    return words - _COMMON


@dataclass(frozen=True, slots=True)
class _Edge:
    target: int
    weight: int
    terms: frozenset[str]


def _links(
    titles: list[str],
    bodies: list[str],
    headings: list[set[str]],
    content: list[set[str]],
    terms: list[set[str]],
    targets: set[str],
) -> list[list[_Edge]]:
    df = Counter(w for bag in terms for w in bag)
    rare = {w for w, n in df.items() if 2 <= n <= 4} - targets
    bags = [bag & rare for bag in terms]
    links: list[list[_Edge]] = [[] for _ in titles]
    for i, title in enumerate(titles):
        for j in range(i):
            if bodies[i] == bodies[j] or title == titles[j]:
                continue
            shared = {w for w in bags[i] & bags[j] if w in content[i] or w in content[j]}
            if not shared:
                continue
            # A rare title named in another body outranks incidental
            # co-occurrence. Section labels repeated across the pool do not.
            named = any(
                shared & headings[a] and _mentions(titles[a], bodies[b])
                for a, b in ((i, j), (j, i))
            )
            scores = []
            for w in shared:
                # A leading entity or a trailing Latin name often appears
                # without the rest of its heading in running text.
                boundary = any(
                    (titles[a].startswith(w) or (_WORD.fullmatch(w) and titles[a].endswith(w)))
                    and w in content[b]
                    for a, b in ((i, j), (j, i))
                )
                strength = 6 - df[w] + 2 * boundary
                if _CODE.fullmatch(w):
                    strength += 6 + 4 * (df[w] == 2)
                elif _WORD.fullmatch(w):
                    strength -= 1
                scores.append(strength)
            scores.sort(reverse=True)
            weight = sum(scores[:2]) + 5 * named
            if weight < 3:
                continue
            for a, b in ((i, j), (j, i)):
                links[a].append(_Edge(b, weight, frozenset(shared)))
    return [sorted(row, key=lambda e: -e.weight)[:_FANOUT] for row in links]


def reorder[Passage: PassageText](
    question: str, pool: Sequence[Passage], baseline: Sequence[Passage]
) -> tuple[Passage, ...]:
    """Keep the first delivered hit, propose at most three connected neighbors.

    Search from both ends so that a direct hit inside a chain can recover
    both its predecessor and successor. Never leave this exact object pool.
    """
    if len(pool) > 64 or len(baseline) > 4 or len(question) > 4096:
        raise ValueError("Invalid path bounds")
    base = tuple(baseline)
    members = {id(p) for p in pool}
    anchors = {id(p) for p in base}
    if len(members) != len(pool) or len(anchors) != len(base) or not anchors <= members:
        raise ValueError("Duplicate or foreign passage")
    if not base or len(pool) <= len(base):
        return base
    if sum(len(p.title) + len(p.body) for p in pool) > 65536:
        return base
    rows = sorted(pool, key=lambda p: (p.title, p.body))
    if len({(p.title, p.body) for p in rows}) != len(rows):
        return base
    query = _normalize(question)
    if not query:
        return base
    titles = [_normalize(p.title) for p in rows]
    bodies = [_normalize(p.body) for p in rows]
    headings = [_features(t) for t in titles]
    content = [_features(b) for b in bodies]
    terms = [t | b for t, b in zip(headings, content, strict=True)]
    targets = _features(query)
    links = _links(titles, bodies, headings, content, terms, targets)
    positions = {id(p): i for i, p in enumerate(rows)}
    original = tuple(positions[id(p)] for p in base)
    first = original[0]
    hits = [bag & targets for bag in terms]
    best = 0
    choice = (first,)

    def visit(path, order, used, covered, score, strong):
        nonlocal best, choice
        # At least one clear link (e.g. two pair-exclusive bigrams,
        # an explicitly named heading or an identifier) must justify change.
        if strong and score > best:
            best, choice = score, order
        if len(order) == 4:
            return
        # At most 6 + 6*12 + 6*12*12 extensions. Each edge must
        # supply new evidence, not a second copy of the same name.
        for left in range(1 if len(path) == 1 else 2):
            for edge in links[path[0] if left else path[-1]]:
                i = edge.target
                fresh = edge.terms - used
                if i in path or not fresh:
                    continue
                weight = edge.weight * len(fresh) // len(edge.terms)
                novel = hits[i] - covered
                relevance = min(6, len(novel)) + 3 * bool(headings[i] & novel)
                relevance += 2 * bool(headings[i] & targets)
                gain = weight + relevance + 2 * (i in original) - 6
                visit(
                    (i, *path) if left else (*path, i),
                    (*order, i),
                    used | edge.terms,
                    covered | hits[i],
                    score + gain,
                    strong or weight >= 8,
                )

    visit((first,), (first,), frozenset(), hits[first], 0, False)
    selected = tuple(dict.fromkeys((*choice, *original)))[:4]
    if set(selected) == set(original):
        return base
    # Do not trade a specific query heading for an off-topic reference
    # when the proposed set also strictly reduces question coverage.
    lost = set(original) - set(selected)
    if any(len(headings[i] & targets) >= 2 for i in lost):
        before = set().union(*(hits[i] for i in original))
        after = set().union(*(hits[i] for i in selected))
        if after < before:
            return base
    return tuple(rows[i] for i in selected)
