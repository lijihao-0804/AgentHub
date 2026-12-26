"""Rank already authorized history, without assuming a business-specific ID format.

The optional filter is a relevance heuristic, never a source of authorization.
Do not infer revision order or a change of permission from unstructured text.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict, deque

from packages.agent_runtime.context.evidence_compaction import select_events

_CODE = re.compile(r"[a-z0-9]+(?:[-_/][a-z0-9]+)*")
_REQUIRED = frozenset({"user", "state", "policy"})


def codes(text: str) -> set[str]:
    """Treat an identifier as a unit. Never match a prefix of another code."""
    return {
        part
        for part in _CODE.findall(unicodedata.normalize("NFKC", text).casefold())
        if re.search("[a-z]", part) and re.search("[0-9]", part)
    }


def focused_history(events: list[dict], *, target: str, question: str) -> list[dict]:
    """Keep connected chains, identifier-free context and protected records.

    Conservative fallback when the target has no explicit reference. A lookup
    key may be defined late and used in an earlier record, so close the graph
    in both directions. Every index belongs to this invocation alone.
    """
    target_tokens = codes(target)
    if len(target_tokens) != 1:
        return [e.copy() for e in events]
    keys = [codes(e["text"]) for e in events]
    by_key = defaultdict(list)
    keep = set()
    roots = target_tokens | codes(question)
    for i, (record, tokens) in enumerate(zip(events, keys, strict=True)):
        if not tokens or record["kind"] in _REQUIRED:
            keep.add(i)
            roots.update(tokens)
        for key in tokens:
            by_key[key].append(i)
    if not any(k in by_key for k in target_tokens):
        return [e.copy() for e in events]
    todo = deque(roots)
    seen = set()
    while todo:
        key = todo.popleft()
        if key not in seen:
            seen.add(key)
            for i in by_key[key]:
                if i not in keep:
                    keep.add(i)
                    todo.extend(keys[i] - seen)
    return [e.copy() for i, e in enumerate(events) if i in keep]


def choose(events, *, target, question, fits):
    focus = focused_history(events, target=target, question=question)
    if fits(focus):
        return focus
    return select_events(
        focus, question=question, target=target, fits=fits, recent=1, filter_common=True
    )
