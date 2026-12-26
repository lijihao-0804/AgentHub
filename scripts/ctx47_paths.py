"""Offline challenger for rare lexical links inside ONE already authorized view.

The policy never resolves identity, authorizes an action or asserts an answer.
The scorer lives separately. Do not use a union of principals' source records.
"""

from __future__ import annotations

import re
from collections import Counter

from packages.agent_runtime.context.evidence_focus import codes
from scripts.ctx47_closure import _GENERIC, _QUOTED, _TIME, _normalize, select

_RUN = re.compile(r"[一-鿿]+|[a-z0-9]+(?:[_/-][a-z0-9]+)*")
_KINDS = frozenset(("policy", "user", "state", "tool", "source", "memory"))


def _terms(text: str):
    result = set()
    for token in _RUN.findall(text):
        if token.isascii():
            if not token.isdecimal() and 3 <= len(token) <= 24:
                result.add(token)
            continue
        for size in range(3, min(len(token), 8) + 1):
            result.update(token[i : i + size] for i in range(len(token) - size + 1))
    result.update(t for t in _QUOTED.findall(text) if _RUN.fullmatch(t))
    return {
        t for t in result if not _GENERIC.search(t) and not _TIME.fullmatch(t) and not t.isdecimal()
    }


def _validate(events, target, question):
    if (
        type(events) is not list
        or len(events) > 32
        or any(
            type(t) is not str or not 1 <= len(t) <= 512 or not t.strip()
            for t in (target, question)
        )
    ):
        raise ValueError("Expected one bounded public prefix")
    for e in events:
        if (
            type(e) is not dict
            or e.keys() != {"kind", "text", "id"}
            or any(type(v) is not str or not v.strip() or len(v) > 512 for v in e.values())
            or e["kind"] not in _KINDS
        ):
            raise ValueError("Expected projected events only")


def expand(events, *, target, question, fits):
    """Follow at most two rare adjacent phrases. Never replace existing rows."""
    _validate(events, target, question)
    kept = select(events, target=target, question=question, fits=fits)
    if not fits(kept):
        raise ValueError("No space for the original selection")
    selected = {e["id"] for e in kept}
    roots = codes(target)
    if len(roots) != 1 or len(kept) == len(events):
        return kept
    text = [_normalize(e["text"]) for e in events]
    frontier = {i for i, e in enumerate(events) if e["id"] in selected and codes(text[i]) == roots}
    if not frontier:
        return kept
    terms = [_terms(t) for t in text]
    frequencies = Counter(t for tokens in terms for t in tokens)
    sought = _terms(_normalize(question)) - roots
    # Repeated overlapping substrings count once, by their longest witness.
    seen = {text[i] for i, e in enumerate(events) if e["id"] in selected}
    for _ in range(2):
        candidates = []
        for i, e in enumerate(events):
            if (
                e["id"] in selected
                or text[i] in seen
                or e["kind"] not in {"source", "tool", "memory"}
            ):
                continue
            strength = 0
            for j in frontier:
                shared = (terms[i] & terms[j]) - roots
                strength = max(
                    strength, max((len(t) for t in shared if frequencies[t] == 2), default=0)
                )
            if strength:
                relevance = max(map(len, terms[i] & sought), default=0)
                candidates.append((strength, relevance, i))
        for _, _, i in sorted(candidates, reverse=True):
            labels = selected | {events[i]["id"]}
            trial = [e.copy() for e in events if e["id"] in labels]
            if fits(trial):
                selected = labels
                seen.add(text[i])
                frontier.add(i)
                kept = trial
                break
        else:
            break
    return kept
