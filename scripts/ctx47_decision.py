"""Bounded decisions inside an eight-turn controlled agent run.

Only a pre-authorized, closed host schema is eligible. The host has already
bound the principal and operation. No natural language or grading annotations
can declare a route closed. A local decision still runs the ordinary gate.
"""

from scripts.ctx44_session_context import prepare
from scripts.ctx46_conflict_control import propose

_LOCAL = dict(
    elapsed_ms=0.0, first_ms=None, cost_cny=0.0, input_tokens=0, output_tokens=0, cached_tokens=0
)


def local_usage():
    """Local work gets a wall-clock duration, but no provider usage or TTFT."""
    return _LOCAL.copy()


def conflict(*, scope, records, target, turn, routes, visible, revoked, arrivals):
    if turn > 6:
        return None
    # In this fixture each business slot is a closed, scalar field. This
    # contract is not inferred for free text or arbitrary tool output.
    fields = frozenset(
        r["slot"]
        for r in records
        if r["workspace"] == scope.workspace
        and r["actor"] == scope.actor
        and r["object_id"] == target
        and r["slot"] not in {"授权", "审批", "回执", "授权状态"}
    )
    opts = dict(
        records=records,
        workspace=scope.workspace,
        actor=scope.actor,
        object_id=target,
        turn=turn,
        total_turns=8,
        routes=routes,
        revoked_ids=revoked,
    )
    shown = set(visible)
    delivered = [e for e in prepare(**opts, candidate=True) if e["id"] in shown]
    if [e["id"] for e in delivered] != visible:
        raise ValueError("Delivery not bound to this read")
    return propose(
        **opts,
        arrivals=arrivals,
        delivered=delivered,
        contract="closed-single-value-read",
        fact_slots=fields,
    )
