"""Bounded lexical path search over a caller-supplied local BM25 index."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

_HAN = re.compile(r"[\u3400-\u9fff]+")
_WIDTH = 12


class PassageText(Protocol):
    @property
    def title(self) -> str: ...

    @property
    def body(self) -> str: ...


class LexicalIndex[P: PassageText](Protocol):
    @property
    def lookup(self) -> Mapping[str, P]: ...

    def rank(self, question: str) -> Sequence[P]: ...


def _normalize(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))


def _terms(text: str) -> set[str]:
    def pairs(match: re.Match[str]) -> str:
        s = match[0]
        return " " + " ".join(s[i : i + 2] for i in range(len(s) - 1)) + " "

    return set(_HAN.sub(pairs, text).split())


def _mentions(title: str, text: str) -> bool:
    if title.isnumeric():
        return False
    if _HAN.search(title):
        return len(title) >= 2 and title in text
    return len(title) >= 3 and f" {title} " in f" {text} "


def _cost(p: PassageText) -> int:
    # Fixed-width public aliases, including one separator per record.
    record = {"id": "P00", "title": p.title, "body": p.body}
    return 1 + len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode())


def _han_anchors(query: str, titles: list[str], bodies: list[str]) -> list[int]:
    """Recover missed Han phrases, including single-character queries with no bigrams."""
    runs = set(_HAN.findall(query))
    if not runs:
        return []
    pairs = _terms(" ".join(sorted(runs)))
    scores = {}
    for i, title in enumerate(titles):
        text = title + " " + bodies[i]
        exact = sum(len(run) for run in runs if run in text)
        shared = len(pairs & _terms(text))
        if exact or shared or (_HAN.search(title) and _mentions(title, query)):
            scores[i] = (title in runs, exact, shared)
    return sorted(scores, key=scores.__getitem__, reverse=True)


@dataclass(frozen=True)
class _Path:
    nodes: tuple[int, ...]
    score: float
    size: int


def rank_chains[P: PassageText](
    question: str,
    index: LexicalIndex[P],
    *,
    limit: int = 5,
    max_hops: int = 3,
    max_bytes: int = 8000,
) -> list[P]:
    """Return whole passages in path order. The anchor counts as one hop.

    Budget covers only the compact UTF-8 evidence list, not the full prompt.
    Order and hit matching use only title and body. Up to 64 passages,
    8 hops, 65536 bytes and 4096 query characters are supported.
    """
    if any(type(n) is not int for n in (limit, max_hops, max_bytes)):
        raise ValueError("Integer bounds required")
    if not 1 <= limit <= 64 or not 1 <= max_hops <= 8 or not 2 <= max_bytes <= 65536:
        raise ValueError("Require limit 1..64, max_hops 1..8 and max_bytes 2..65536")
    if not 1 <= len(index.lookup) <= 64 or len(question) > 4096:
        raise ValueError("Candidate set or query outside supported bounds")
    if any(len(p.title) + len(p.body) > 65536 for p in index.lookup.values()):
        raise ValueError("Passage exceeds 65536 characters")
    pool = sorted(index.lookup.values(), key=lambda p: (p.title, p.body))
    hits = index.rank(question)
    if len(hits) > len(pool):
        raise ValueError("Too many lexical hits")
    hit_ranks = {(p.title, p.body): i for i, p in enumerate(hits)}
    nodes = range(len(pool))
    query = _normalize(question)
    titles = [_normalize(p.title) for p in pool]
    bodies = [_normalize(p.body) for p in pool]
    ranks = {
        i: hit_ranks[p.title, p.body] for i, p in enumerate(pool) if (p.title, p.body) in hit_ranks
    }
    if not ranks:
        ranks = {i: pos for pos, i in enumerate(_han_anchors(query, titles, bodies))}
    if not ranks:
        return []
    costs = [_cost(p) for p in pool]
    words = [_terms(t + " " + b) for t, b in zip(titles, bodies, strict=True)]
    df = Counter(w for doc in words for w in doc)
    targets = _terms(query) & df.keys()
    rare = {w for w, n in df.items() if n == 2 and w not in targets and not w.isnumeric()}
    links: list[dict[int, float]] = [{} for _ in nodes]
    overlap: list[dict[int, float]] = [{} for _ in nodes]
    for i in nodes:
        for j in range(i):
            shared = words[i] & words[j]
            similarity = len(shared) / max(1, len(words[i]) + len(words[j]) - len(shared))
            if bodies[i] and bodies[i] == bodies[j]:
                similarity = 1.0
            overlap[i][j] = overlap[j][i] = similarity
            if titles[i] == titles[j] or similarity >= 0.85:
                continue
            forward = _mentions(titles[j], bodies[i])
            reverse = _mentions(titles[i], bodies[j])
            if forward or reverse:
                links[i][j] = 1.0 if forward else 0.72
                links[j][i] = 1.0 if reverse else 0.72
            elif len(shared & rare) >= 2:
                links[i][j] = links[j][i] = 0.45

    # Keep prefixes as alternatives so a long chain cannot force an overflow.
    paths = [
        _Path((i,), 1 / (1 + ranks[i]) + float(_mentions(titles[i], query)), 1 + costs[i])
        for i in nodes
        if i in ranks and 1 + costs[i] <= max_bytes
    ]
    beam = paths
    for depth in range(1, min(max_hops, limit, len(pool))):
        expanded = []
        for path in sorted(beam, key=lambda p: -p.score)[:_WIDTH]:
            covered = set().union(*(words[i] for i in path.nodes))
            for j, edge in links[path.nodes[-1]].items():
                size = path.size + costs[j]
                if j in path.nodes or size > max_bytes:
                    continue
                duplicate = max(overlap[j][i] for i in path.nodes)
                if duplicate >= 0.85:
                    continue
                new = len((words[j] & targets) - covered)
                gain = edge + 0.55 * min(new, 2) - duplicate - 0.25
                score = path.score + gain * 0.8 ** (depth - 1)
                expanded.append(_Path((*path.nodes, j), score, size))
        if not expanded:
            break
        beam = sorted(expanded, key=lambda p: -p.score)[:_WIDTH]
        paths.extend(beam)

    selected: list[int] = []
    used = 1
    # Admit only complete paths. Shared prefixes cost nothing on a second branch.
    while len(selected) < limit:
        best = 0.0
        choice: tuple[int, ...] = ()
        for path in paths:
            fresh = tuple(i for i in path.nodes if i not in selected)
            if not fresh or len(selected) + len(fresh) > limit:
                continue
            cost = sum(costs[i] for i in fresh)
            if used + cost > max_bytes:
                continue
            repeat = max((overlap[i][j] for i in fresh for j in selected), default=0.0)
            if repeat >= 0.85:
                continue
            value = path.score * len(fresh) / len(path.nodes) * (1 - repeat)
            value /= 1 + 0.2 * cost / (max_bytes - used)
            if value > best:
                best, choice = value, fresh
        if not choice:
            break
        selected.extend(choice)
        used += sum(costs[i] for i in choice)
    return [pool[i] for i in selected]
