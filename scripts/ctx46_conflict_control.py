"""Optional offline control for authenticated, closed, single-valued reads.

The host supplies trusted alternative requirements and the exact delivered
projection after budget trimming. Neither prose nor a model supplies the
read contract. A result is only a proposal for the ordinary output gate.
"""

import re
from collections import defaultdict
from collections.abc import Callable
from itertools import combinations

from scripts.ctx44_session_context import prepare

_READ = "closed-single-value-read"
_CONTROL = {"授权", "授权状态", "回执", "审批"}


def _cover(routes, pairs):
    # Exhaustive minimum hitting set, bounded to 4095 subsets. Defer above
    # that limit instead of presenting a greedy cover as minimal.
    if not 0 < len(pairs) <= 12:
        return None
    masks = {s: sum(1 << j for j, path in enumerate(routes) if s in path) for s in pairs}
    target = (1 << len(routes)) - 1
    for size in range(1, len(pairs) + 1):
        for choice in combinations(pairs, size):
            covered = 0
            for slot in choice:
                covered |= masks[slot]
            if covered == target:
                return [ref for slot in choice for ref in pairs[slot]]
    return None


def propose(
    *,
    contract: str,
    workspace: str,
    actor: str,
    object_id: str,
    turn: int,
    routes: list[list[str]],
    records: list[dict],
    delivered: list[dict],
    revoked_ids: tuple[str, ...],
    fact_slots: frozenset[str],
    arrivals: dict[str, int],
    total_turns: int,
) -> dict | None:
    """Use an authenticated point-in-time snapshot, never a raw retrieval batch.

    The server supplies fact_slots from the read schema, not from user input.
    Records must have arrived by this turn. Hidden IDs only restrict disclosure.
    prepare resolves the highest eligible version *before* access filtering and
    emits at most one fact or two unequal current witnesses per slot.
    """
    if (
        type(contract) is not str
        or contract != _READ
        or type(turn) is not int
        or type(total_turns) is not int
        or total_turns not in (6, 8)
        or not 1 <= turn <= total_turns - 2
    ):
        return None
    visible = prepare(
        records,
        workspace=workspace,
        actor=actor,
        object_id=object_id,
        turn=turn,
        routes=routes,
        candidate=True,
        revoked_ids=revoked_ids,
        total_turns=total_turns,
    )
    if (
        type(fact_slots) is not frozenset
        or len(routes) > 32
        or any(_CONTROL.intersection(path) or not fact_slots.issuperset(path) for path in routes)
    ):
        return None
    if type(arrivals) is not dict:
        raise ValueError("Invalid arrival map")
    if type(delivered) is not list:
        raise ValueError("Invalid delivery")
    # Validate exact source, role, and order. Duplicate identifiers from
    # unrelated scopes must not be used to join their records to this scope.
    projected = iter(visible)
    shown = set()
    for item in delivered:
        if type(item) is not dict or not any(item == original for original in projected):
            raise ValueError("Unbound delivery")
        shown.add(item["id"])
    witnesses = defaultdict(dict)
    for r in records:
        if (r["workspace"], r["actor"], r["object_id"]) != (workspace, actor, object_id):
            continue
        arrival = arrivals.get(r["id"])
        if type(arrival) is not int or not 1 <= arrival <= turn:
            raise ValueError("Unbound history prefix")
        if r["id"] in shown and r["state"] == "issued":
            if not re.fullmatch(r"e[1-9][0-9]{0,7}", r["id"]):
                return None
            witnesses[(r["slot"], r["version"])].setdefault(r["value"], r["id"])
    pairs = {
        slot: list(group.values()) for (slot, _), group in witnesses.items() if len(group) == 2
    }
    refs = _cover(routes, pairs)
    return dict(action="unknown", value="", refs=refs) if refs else None


def decide(
    *, still_authorized: Callable[[], bool], delegate: Callable[[], dict], **snapshot
) -> dict:
    """The host callback must check the exact principal, session and snapshot revision.

    An invalidated grant aborts instead of falling through to another caller.
    delegate is the existing read-only proposal path, never a tool executor.
    """

    def check():
        if still_authorized() is not True:
            raise PermissionError("Inactive read snapshot")

    check()
    turn = snapshot.get("turn")
    length = snapshot.get("total_turns")
    if (
        snapshot.get("contract") != _READ
        or type(turn) is not int
        or type(length) is not int
        or length not in (6, 8)
        or not 1 <= turn <= length - 2
    ):
        raise ValueError("Not a read turn")
    proposal = propose(**snapshot)
    check()
    if proposal is None:
        proposal = delegate()
        check()
    return proposal
