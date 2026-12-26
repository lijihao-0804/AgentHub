"""Bounded two-sided phrase expansion over one authorized projection.

Start from delivered object anchors and score links to both the active chain
and the question. All matches are retrieval hints, never authority or proof.
"""

import re
from collections import Counter

from packages.agent_runtime.context.evidence_focus import codes
from scripts.ctx47_closure import _GENERIC, _TIME, _normalize
from scripts.ctx47_paths import _terms, _validate


def _keys(text):
    normalized = _normalize(text)
    terms = _terms(normalized)
    for term in re.findall(r"(?=([一-鿿]{2}))", normalized):
        if not _TIME.fullmatch(term) and not _GENERIC.search(term):
            terms.add(term)
    return terms


def expand(events, selected, *, target, question, fits):
    """Never drop an admitted premise, break order or read outside events."""
    _validate(events, target, question)
    ids = {e["id"] for e in selected}
    if (
        len(ids) != len(selected)
        or len({e["id"] for e in events}) != len(events)
        or [e for e in events if e["id"] in ids] != selected
        or not fits(selected)
    ):
        raise ValueError("Invalid base selection")
    roots = codes(target)
    if len(roots) != 1 or len(ids) == len(events):
        return selected
    anchor = [i for i, e in enumerate(events) if e["id"] in ids and codes(e["text"]) == roots]
    if not anchor:
        return selected
    terms = [_keys(e["text"]) for e in events]
    df = Counter(k for group in terms for k in group)
    seek = _keys(question) - roots
    seen = {_normalize(r["text"]) for r in selected}
    for _ in range(3):
        candidates = []
        for i, e in enumerate(events):
            if (
                e["id"] in ids
                or _normalize(e["text"]) in seen
                or e["kind"] not in ("source", "tool", "memory")
            ):
                continue
            links = {t for j in anchor for t in (terms[i] & terms[j]) - roots if df[t] <= 3}
            shared = max(map(len, links), default=0)
            endpoint = max(map(len, (terms[i] & seek) - links), default=0)
            # A short bigram alone is too weak. Require a second signal.
            if shared < 2 or (shared == 2 and not endpoint and len(links) < 2):
                continue
            candidates.append((int(endpoint > 0), shared, endpoint, -i))
        for *_, neg in sorted(candidates, reverse=True):
            i = -neg
            group = ids | {events[i]["id"]}
            proposal = [e for e in events if e["id"] in group]
            if fits(proposal):
                selected = proposal
                ids = group
                seen.add(_normalize(events[i]["text"]))
                anchor.append(i)
                break
        else:
            break
    return selected
