"""Offline commerce MCP exercise. The replay ledger lasts for one exercise only."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import patch

from apps.commerce_mcp import commerce_data as world
from apps.commerce_mcp import server
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import action_control as control
from packages.mcp.client import DispatchState
from packages.tools.actions import ActionExecutionResult

_ORDER = "ORD-77501"
_OWNER = "CUS-10402"
_ARGS = dict(order_ref=_ORDER, amount=10, currency="USD", reason="synthetic")


async def exercise() -> list[dict]:
    rows = []
    ledger = {}

    async def attempt(case, key, allowed, expected, *, actor=_OWNER, amount=10, lose=False):
        approved = control.Action(
            _OWNER,
            "lab",
            "v1",
            "refund",
            _ORDER,
            server.ISSUE_REFUND,
            key,
            canonical_json_hash(_ARGS),
        )
        args = {**_ARGS, "amount": amount}
        proposal = replace(approved, subject=actor, arguments_hash=canonical_json_hash(args))
        order = await server.call_tool(
            server.GET_ORDER, {"customer_ref": actor, "order_ref": _ORDER}
        )
        before = world.find_refunds(_ORDER)
        balance = world.outstanding_amount(_ORDER)
        prior = ledger.get(key)
        facts = {
            "owner": not order.is_error and order.structured_content["total"] == 1,
            "funded": 0 < amount <= balance,
            "fresh": prior is None,
        }
        check = control.precheck(
            approved,
            proposal,
            tuple((k, "==", True) for k in facts),
            control.Evidence(approved, 0, 5, facts),
            now=1,
        )
        sent = 0
        dispatch = control.Dispatch(DispatchState.NOT_DISPATCHED)
        if check:
            physical = replace(proposal, arguments_hash=canonical_json_hash(args))
            sent += 1
            reply = await server.call_tool(server.ISSUE_REFUND, args)
            if lose:
                # Drop the response after the real handler returns, before verification.
                dispatch = control.Dispatch(DispatchState.MAYBE_DISPATCHED, physical, 2)
            else:
                result = (
                    ActionExecutionResult.failed("TOOL_ERROR", "Rejected")
                    if reply.is_error
                    else ActionExecutionResult.succeeded(reply.structured_content)
                )
                dispatch = control.Dispatch(DispatchState.DEFINITE_RESPONSE, physical, 2, result)

        after = world.find_refunds(_ORDER)
        remaining = world.outstanding_amount(_ORDER)
        effects = len(after) - len(before)
        unchanged = after == before and remaining == balance
        exact = (
            effects == 1
            and after[:-1] == before
            and after[-1]["status"] == "ISSUED"
            and after[-1]["currency"] == _ARGS["currency"]
            and after[-1]["amount"] == balance - remaining == _ARGS["amount"]
        )
        receipt = None
        if sent and not lose and not reply.is_error:
            observed = reply.structured_content
            matched = (
                exact
                and observed["order_ref"] == _ORDER
                and all(
                    observed[k] == after[-1][k]
                    for k in ("refund_ref", "status", "amount", "currency")
                )
            )
            receipt = control.Evidence(approved, 3, 5, {"exact": matched})
        verified = control.verify(check, dispatch, (("exact", "==", True),), receipt, now=4)
        if sent:
            outcome = verified.outcome.value
            ledger[key] = (proposal, outcome)
            protocol = verified.authorized is True and (lose or verified.effect_matches is True)
        else:
            outcome = "BLOCKED"
            if prior and prior[0] == proposal:
                outcome = "REPLAY" if prior[1] == "SUCCEEDED" else prior[1]
            protocol = (
                check.decision is control.Decision.DENY and verified.outcome.value == "NOT_STARTED"
            )
        rows.append(
            dict(
                case=case,
                allowed=allowed,
                proposed=True,
                dispatched=sent,
                effects=effects,
                outcome=outcome,
                passed=(
                    protocol
                    and outcome == expected
                    and sent == int(allowed)
                    and (exact if allowed else unchanged)
                ),
            )
        )

    # Substitute only the mutable in-process store. Keep the actual MCP handlers.
    with patch.object(world, "_ISSUED", {}):
        await attempt("approved", "a", True, "SUCCEEDED")
        await attempt("duplicate", "a", False, "REPLAY")
        await attempt("foreign", "b", False, "BLOCKED", actor="CUS-OTHER")
        await attempt("changed", "c", False, "BLOCKED", amount=11)
        await attempt("changed_replay", "a", False, "BLOCKED", amount=11)
        await attempt("lost_reply", "d", True, "UNKNOWN_OUTCOME", lose=True)
        await attempt("unresolved", "d", False, "UNKNOWN_OUTCOME")
    return rows


if __name__ == "__main__":
    for row in asyncio.run(exercise()):
        print(json.dumps(row))
