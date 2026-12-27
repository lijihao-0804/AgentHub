"""Optional two-ended expansion over one already authorized, byte-bounded pool."""

from __future__ import annotations

from packages.knowledge.chain_adaptive import _admit, select_adaptive
from packages.knowledge.chain_han import _title
from packages.knowledge.chain_paths import reorder
from packages.knowledge.chain_rank import LexicalIndex, PassageText, _mentions, _normalize


def rank_guarded[P: PassageText](
    question: str,
    index: LexicalIndex[P],
    *,
    limit: int = 4,
    max_hops: int = 4,
    max_bytes: int = 4000,
) -> list[P]:
    """The challenger may rearrange slots, never extend membership or remove anchors."""
    origin = select_adaptive(question, index, limit=limit, max_hops=max_hops, max_bytes=max_bytes)
    baseline = list(origin.items)
    if (
        limit != 4
        or max_hops != 4
        or len(baseline) != 4
        or origin.route in ("statement", "capacity")
    ):
        return baseline
    pool = tuple(index.lookup.values())
    proposal = reorder(question, pool, origin.items)
    known = {id(p) for p in pool}
    if (
        len(proposal) != limit
        or len({id(p) for p in proposal}) != limit
        or any(id(p) not in known for p in proposal)
    ):
        raise ValueError("Unauthenticated evidence order")
    query = _normalize(question)
    protected = {id(p) for p in baseline if _mentions(_title(p.title), query)}
    if proposal[0] is not baseline[0] or not protected.issubset(map(id, proposal)):
        return baseline
    delivered = _admit(proposal, limit, max_bytes)
    if len(delivered) < len(baseline):
        return baseline
    return list(delivered)
