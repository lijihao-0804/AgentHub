"""Offline CTX experiment selection over an authorized chronological event view.

This is a per-question candidate, not checkpoint state. Reauthorize the original
events each turn and admit the full assembled request, including tool exchanges,
with ContextBudgetPolicy. An observation never grants permission to act.
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from math import sqrt

PROTECTED_KINDS = frozenset({"user", "policy", "state"})
_SENTENCE = re.compile(r"[。！？!?；;\n]+|[.](?=\s|$)")
_TOKEN = re.compile(r"[a-z0-9]+(?:[-_./][a-z0-9]+)*|[\u3400-\u9fff]+")
_HAN = re.compile(r"[\u3400-\u9fff]")


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _terms(text: str) -> set[str]:
    terms = set()
    for word in _TOKEN.findall(text):
        if len(word) > 1 and _HAN.match(word):
            terms.update(word[i : i + 2] for i in range(len(word) - 1))
        else:
            terms.add(word)
    return terms


def _target_pattern(target: str) -> re.Pattern | None:
    if not target:
        return None
    # Distinguish adjacent serial numbers while allowing Chinese text on either side.
    left = r"(?<![a-z0-9])" if re.match("[a-z0-9]", target) else ""
    right = r"(?![a-z0-9])" if re.match("[a-z0-9]", target[-1]) else ""
    return re.compile(left + re.escape(target) + right)


def select_events(
    events: list[dict],
    *,
    question: str,
    target: str,
    fits: Callable[[list[dict]], bool],
    recent: int = 2,
    filter_common: bool = False,
) -> list[dict]:
    """Keep protected events, then rank whole observations under the caller's budget.

    Recency is a preference, so a large trailing observation cannot crowd out
    a short object-specific fact. IDs are opaque and never influence the rank.
    """
    if type(recent) is not int or recent < 0:
        raise ValueError("recent must be a non-negative integer")
    keep = {i for i, event in enumerate(events) if event["kind"] in PROTECTED_KINDS}

    def snapshot(indices: set[int]) -> list[dict]:
        return [events[i].copy() for i in sorted(indices)]

    if not fits(snapshot(keep)):
        raise ValueError("Protected context exceeds the input budget")

    # Deduplicate only identical observations from the same channel. Never
    # merge distinct numbers, punctuation, revisions or protected events.
    latest = {}
    for i, event in enumerate(events):
        if i not in keep:
            latest[event["kind"], event["text"]] = i
    if not latest:
        return snapshot(keep)

    query = _terms(_normalize(question))
    entity = _target_pattern(_normalize(target).strip())
    sentences = {}
    frequency = Counter()
    for i in sorted(keep.union(latest.values())):
        parts = _SENTENCE.split(_normalize(events[i]["text"]))
        sentences[i] = [(_terms(s), bool(entity and entity.search(s))) for s in parts if s]
        frequency.update(set().union(*(words for words, _ in sentences[i])))

    # A rare shared code or phrase can join a state to its definition. Only
    # propagate through an admitted sentence, with decay on successive hops.
    weights = {word: 1 / sqrt(count) for word, count in frequency.items()}
    links: dict[str, float] = {}
    # Shared boilerplate is a poor join key. Allow pairs even in tiny views.
    max_frequency = max(2, len(sentences) // 2)

    if filter_common:
        # Repeating metadata is not a reason to retain a record by itself.
        # Exact object matches, protected events and the tail are independent.
        query = {word for word in query if frequency[word] <= max_frequency}

    def bridge(words: set[str]) -> float:
        return max((links.get(word, 0.0) for word in words), default=0.0)

    def expand(words: set[str], strength: float) -> None:
        for word in words - query:
            if 1 < frequency[word] <= max_frequency:
                links[word] = max(links.get(word, 0.0), strength * weights[word])

    for i in keep:
        for words, match in sentences[i]:
            expand(words, 4.0 if match else 1.0)

    candidates = {}
    for i in latest.values():
        density = 1 / sqrt(1 + len(events[i]["text"]) / 100)
        parts = []
        for words, match in sentences[i]:
            overlap = sum(weights[word] for word in sorted(words & query))
            direct = (6.0 if match else 0.0) + min(4.0, 2 * overlap)
            parts.append((words, direct))
        candidates[i] = (density, parts)

    while candidates:
        best = (0.0, -1)
        for i, (density, parts) in candidates.items():
            score = 0.0
            for words, direct in parts:
                score = max(score, direct + bridge(words))
            age = len(events) - 1 - i
            if score < 0.5 and age >= recent:
                continue
            rank = density * (score + (1.0 if age < recent else 0.0)) + 0.2 / (age + 1)
            best = max(best, (rank, i))
        _, index = best
        if index < 0:
            break
        _, parts = candidates.pop(index)
        if not fits(snapshot(keep | {index})):
            continue
        keep.add(index)
        for words, direct in parts:
            expand(words, 4.0 if direct >= 2 else bridge(words) * 0.65)
    return snapshot(keep)
