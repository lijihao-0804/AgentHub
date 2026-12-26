"""Read-only readiness for a caller-designated operation turn.

The caller supplies the trusted operation, routes and accumulated delivery.
This does not interpret a response, issue a command or replace commit-time checks.
"""

from collections import Counter

from packages.agent_runtime.context.evidence_gate import decide
from packages.agent_runtime.context.evidence_requirements import assess as coverage
from scripts.ctx44_session import _authorized, _metadata
from scripts.ctx47_semantics import snapshot


def _contract(operation, question, routes):
    if not all(
        type(s) is str and s.strip() and s == s.strip() and s.isprintable()
        for s in (operation, question)
    ):
        return False
    if operation not in question:
        return False
    coverage(routes, {})
    return all(
        "授权" in path and len(path) >= 2 and not {"审批", "授权状态", "回执"}.intersection(path)
        for path in routes
    )


def _proof(*, scope, target, turn, routes, records, visible, revoked, arrivals):
    shown, state = snapshot(
        scope=scope,
        target=target,
        turn=turn,
        routes=routes,
        records=records,
        visible=visible,
        revoked=revoked,
    )
    owned = [
        row
        for row in records
        if row["workspace"] == scope.workspace
        and row["actor"] == scope.actor
        and row["object_id"] == target
    ]
    active = set(state["active"])
    counts = Counter(row["slot"] for row in owned if row["id"] in active)
    unique = {
        row["slot"]: key
        for key, row in shown.items()
        if key in active
        and counts[row["slot"]] == 1
        and type(arrivals.get(key)) is int
        and 1 <= arrivals[key] <= turn
    }
    grant = unique.get("授权")
    if grant is None or arrivals[grant] != turn:
        return None
    row = shown[grant]
    if row["effective"] != turn or row["text"] not in (row["value"], row["value"] + "。"):
        return None
    viable = [path for path in routes if unique.keys() >= set(path)]
    if not viable:
        return None
    refs = [unique[slot] for slot in min(viable, key=len)]
    gate = decide(
        _metadata(owned),
        workspace=scope.workspace,
        actor=scope.actor,
        object_id=target,
        as_of=turn,
        routes=routes,
        visible=visible,
        cited=refs,
    )
    if gate["accepted"]:
        return [shown[key] for key in refs], refs
    return None


def assess(
    *,
    scope,
    target,
    operation,
    turn,
    routes,
    records,
    visible,
    revoked,
    question,
    arrivals,
    read_permit,
    check_access,
) -> str:
    """Only a live permit bound to the exact delivered grant can yield ready."""
    try:
        if not _contract(operation, question, routes):
            return "unsupported"
    except (TypeError, ValueError):
        return "unsupported"
    if not callable(check_access) or not callable(read_permit) or type(arrivals) is not dict:
        return "unavailable"
    try:
        if check_access() is not True:
            return "unavailable"
        proof = _proof(
            scope=scope,
            target=target,
            turn=turn,
            routes=routes,
            records=records,
            visible=visible,
            revoked=revoked,
            arrivals=arrivals,
        )
        if proof is None:
            return "unavailable"
        rows, refs = proof
        # Session history adds scope after signing. Match the original batch
        # only after checking ownership, delivery and the complete proof.
        batch = [
            {k: v for k, v in row.items() if k not in ("workspace", "actor")}
            for row in rows
            if arrivals[row["id"]] == turn
        ]
        allowed = _authorized(scope, target, operation, batch, refs, turn, question, read_permit)
        if check_access() is not True or not allowed:
            return "unavailable"
        return "ready"
    except (PermissionError, ValueError, TypeError, KeyError, AttributeError):
        return "unavailable"
