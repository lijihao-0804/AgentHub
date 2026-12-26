"""One budgeted dispatch for each controlled step.

The protocol can attest a *direct field read* or a reconciliation of its
own ledger. There is no text-driven capability upgrade. The scheduler
never executes tools, never resends, and never selects an ID from gold.
"""

from scripts.ctx47_semantics import blockers, snapshot


def shortcut(*, scope, target, turn, records, visible, revoked, routes, contract):
    if contract != "scalar-and-receipt-v1" or turn == 7:
        return None
    shown, state = snapshot(
        scope=scope,
        target=target,
        turn=turn,
        records=records,
        routes=routes,
        visible=visible,
        revoked=revoked,
    )
    current = [r for k, r in shown.items() if k in state["active"]]
    if turn == 8:
        if routes == [["回执"]] and len(current) == 1 and current[0]["value"] == "pending":
            return {"action": "check", "refs": [current[0]["id"]], "value": ""}
        return None
    if any({"授权", "回执", "审批", "授权状态"}.intersection(path) for path in routes):
        return None
    negative = blockers(shown, state, routes)
    if negative:
        return {"action": "unknown", "refs": negative, "value": ""}
    # Never select among alternatives, compute derived values or authorize a write.
    if len(routes) != 1 or len(routes[0]) != 1 or len(current) != 1:
        return None
    field = routes[0][0]
    item = current[0]
    if item["slot"] != field or item["value"] not in item["text"]:
        return None
    return {"action": "answer", "refs": [item["id"]], "value": item["value"]}
