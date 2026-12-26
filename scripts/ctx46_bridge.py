"""Diagnostic second pass for links expressed by names rather than codes.

Inputs are one fresh authorized history. Retain the entire first proposal
including protected records, and use remaining budget for lexical links.
This selector neither grants access nor classifies evidence as authoritative.
"""

from collections.abc import Callable

from packages.agent_runtime.context.evidence_compaction import select_events
from packages.agent_runtime.context.evidence_focus import choose


def supplement(
    events: list[dict],
    *,
    target: str,
    question: str,
    fits: Callable[[list[dict]], bool],
    max_additions: int = 2,
) -> list[dict]:
    """Return a chronological superset of the original selection, or fail closed."""
    if type(max_additions) is not int or not 0 <= max_additions <= 8:
        raise ValueError("Invalid extra-record budget")
    if any(type(e.get("id")) is not str or not e["id"].strip() for e in events):
        raise ValueError("Missing evidence label")
    if len({e["id"] for e in events}) != len(events):
        raise ValueError("Ambiguous evidence labels")
    original = choose(events, target=target, question=question, fits=fits)
    if not max_additions or len(original) == len(events):
        return original
    selected = {r["id"] for r in original}

    def union(rows):
        ids = selected.union(r["id"] for r in rows)
        return [r.copy() for r in events if r["id"] in ids]

    def room(rows):
        combined = union(rows)
        return len(combined) - len(original) <= max_additions and fits(combined)

    # Recency alone must never trigger an addition. Neither ranking nor
    # admission sees gold, private event IDs or records outside the grant.
    ranked = select_events(
        events, question=question, target=target, fits=room, recent=0, filter_common=True
    )
    return union(ranked)
