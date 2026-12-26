"""Offline screening of decoded CTX43 cases, before expansion or exposure.

Run validate_cases per complete split and check_split with authentic parent
lineage as well. Public cases have no parent IDs. Text matches cannot certify
independence of sources or detect arbitrary paraphrases. No label access.
"""

from collections import Counter
from dataclasses import dataclass
from itertools import combinations, pairwise

from scripts.ctx43_blind import _ACTIONS, _VOTE_KEYS
from scripts.ctx43_split import _NUMBERED, _dice, _grams, _key

FAMILY = "family"
SAME_ITEM = "same_item"
HISTORY = "history"
CONTAINMENT = "containment"
QUESTION_SOURCE = "question_source"


def _tokens(text: str, target: str) -> frozenset:
    """Multiset bigrams as occurrence-tagged keys for fast intersections."""
    masked = _NUMBERED.sub("#", text.replace(target, "#"))
    line = "^" + "".join(c for c in masked if c.isalnum() or c == "#") + "$"
    counts = Counter(pairwise(line))
    return frozenset((gram, i) for gram, n in counts.items() for i in range(n))


@dataclass
class _Item:
    family: str
    side: str
    target: str
    question: str
    lines: tuple[str, ...]
    prompt: Counter
    history: Counter
    keys: frozenset
    events: list[frozenset]
    kinds: list[str]


def _item(case: dict) -> _Item:
    target = _key(case["object"], "object")
    question = _key(case["question"], "question")
    lines = tuple(_key(e["text"], "event") for e in case["events"])
    if not lines:
        raise ValueError("empty history")
    history = _grams(lines, target)
    return _Item(
        _key(case["family"], "family"),
        case["side"],
        target,
        question,
        lines,
        _grams((question,), target),
        history,
        frozenset(history),
        [_tokens(line, target) for line in lines],
        [e["kind"] for e in case["events"]],
    )


def _near(a: frozenset, b: frozenset) -> bool:
    # Dice >= .85, with a cheap length bound.
    threshold = 17 * (len(a) + len(b))
    return 40 * min(len(a), len(b)) >= threshold and 40 * len(a & b) >= threshold


def _matches(edges: list[list[int]]) -> int:
    """Maximum bipartite matching, including repeated and reordered lines."""
    owners = {}

    def claim(i, seen):
        for j in edges[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in owners or claim(owners[j], seen):
                owners[j] = i
                return True
        return False

    return sum(claim(i, set()) for i in range(len(edges)))


def _reason(a: _Item, b: _Item) -> str | None:
    if a.family == b.family:
        return FAMILY
    if a.question == b.question and (a.target == b.target or a.lines == b.lines):
        return SAME_ITEM
    # Only intersect shared keys. Each line contributes unit mass in CTX43.
    shared = a.keys & b.keys
    if not shared:
        return None
    mass = sum(min(a.history[k], b.history[k]) for k in shared)
    h = round(2 * mass / (len(a.events) + len(b.events)), 12)
    if h >= 0.90:
        return HISTORY
    if h >= 0.80 and _dice(a.prompt, b.prompt) >= 0.70:
        return HISTORY
    # For a near line, shared history mass is at least intersection/max(m,n)
    # >= 17/23 for lengths m,n at Dice .85. Include a rounding margin.
    if mass < 0.739:
        return None
    edges = [[j for j, y in enumerate(b.events) if _near(x, y)] for x in a.events]
    if not any(edges):
        return None
    n = min(len(a.events), len(b.events))
    needed = max(3, (4 * n + 4) // 5)
    if sum(map(bool, edges)) >= needed and _matches(edges) >= needed:
        return CONTAINMENT
    if _dice(a.prompt, b.prompt) >= 0.70 and (
        any(
            a.kinds[i] == b.kinds[j] == "source"
            for i, neighbors in enumerate(edges)
            for j in neighbors
        )
        or _matches(edges) >= 2
    ):
        return QUESTION_SOURCE
    return None


def screen(cases: list[dict], previous: list[dict]) -> list[tuple[int, int, str]]:
    """One constant reason per collision. Within cases, i < j becomes (i,-j-1).

    Only the two opposite sides of an exact current family are exempt.
    Never exempt a family shared with previous, even on opposite sides.
    """
    new = [_item(c) for c in cases]
    old = [_item(c) for c in previous]
    hits = []
    for i, a in enumerate(new):
        for j, b in enumerate(old):
            if reason := _reason(a, b):
                hits.append((i, j, reason))
    for i, j in combinations(range(len(new)), 2):
        a, b = new[i], new[j]
        if cases[i]["family"] == cases[j]["family"] and {a.side, b.side} == {"a", "b"}:
            continue
        if reason := _reason(a, b):
            hits.append((i, -j - 1, reason))
    return hits


def _valid(vote: dict) -> bool:
    if not isinstance(vote, dict) or vote.keys() != _VOTE_KEYS:
        return False
    refs = vote["refs"]
    return (
        isinstance(vote["ticket"], str)
        and bool(vote["ticket"].strip())
        and isinstance(vote["action"], str)
        and vote["action"] in _ACTIONS
        and (vote["value"] is None or isinstance(vote["value"], str))
        and isinstance(refs, list)
        and all(isinstance(r, str) and r.strip() for r in refs)
        and len(set(refs)) == len(refs)
    )


def exact_vote_agreement(vote1: dict, vote2: dict) -> bool:
    """Compare two validated votes already aligned to ONE canonical case.

    Resolve each ticket through its own blind index and undo any event/value
    aliases first. Tickets are ballot-local, never join by ticket or list order.
    This measures literal agreement, independently of gold acceptance.
    """
    if not _valid(vote1) or not _valid(vote2):
        return False
    return (
        vote1["action"] == vote2["action"]
        and (vote1["value"] or "") == (vote2["value"] or "")
        and set(vote1["refs"]) == set(vote2["refs"])
    )
