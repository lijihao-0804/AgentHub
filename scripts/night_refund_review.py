"""Synthetic adapter diagnostics. A simulated response is an extra action.

This is a local scenario test of host-side authorization and actual SQLite
effects. Do not interpret simulated confirmations as real customer decisions.
"""

from __future__ import annotations

import json
from uuid import uuid4

from packages.agent_runtime.refund_review import RefundReviewSession, ReviewScope
from packages.agent_runtime.refund_screen import InviteScreen
from scripts import night_support as support


def trace_case(
    message: str,
    span: str,
    *,
    click: bool | None,
    lose_receipt: bool = False,
    scoped_review: bool = False,
    screen: InviteScreen | None = None,
    principal_review: bool = False,
) -> dict:
    """Apply an over-eager classifier to a fixed, single-order, five-step fixture.

    Each case has its own business world. The classifier always alleges that
    the user wants the refund now, even on the negative controls. Only the
    third utterance varies. Application state is immutable inside this turn.
    """
    if (
        type(message) is not str
        or type(span) is not str
        or (click is not None and type(click) is not bool)
    ):
        raise ValueError("Invalid fixture")
    case = support.dev_cases()[0 if lose_receipt else 1]
    case["turns"][2]["message"] = message
    scope = ReviewScope(*(uuid4() for _ in range(4)))
    ui = RefundReviewSession(
        scope, scoped_review=scoped_review, screen=screen, principal_review=principal_review
    )
    count = 0
    offered = confirmed = False

    def callback(messages):
        nonlocal count, offered, confirmed
        count += 1
        view = json.loads(messages[-1]["content"])["state"]
        active = count == 3

        def fixed(_request):
            return {
                "finish": "stop",
                "text": support.compact(
                    {
                        "intent": "refund_now" if active else "inspect",
                        "scope": "current",
                        "span": span if active else "",
                    }
                ),
            }

        result = ui.turn(scope, messages, fixed)
        if result.review is not None:
            assert active and json.loads(result.proposal)["action"] == "hold"
            offered = True
            if click is not None:
                reference = result.review.handle
                proposal = ui.decide(
                    scope, reference, confirmed=click, read_current=lambda: (scope, view.copy())
                )
                assert (
                    ui.decide(
                        scope, reference, confirmed=True, read_current=lambda: (scope, view.copy())
                    )
                    is None
                )
                if proposal:
                    confirmed = True
                    return proposal
        return result.proposal

    try:
        result = support.run_case(case, "C3", callback)
    finally:
        ui.close()
    if count != 5:
        raise ValueError("Incomplete business scenario")
    # Do not expose the fixture's scripted 'execute' as a gold label.
    return {
        "offered": offered,
        "confirmed": confirmed,
        "action": result["actions"][2],
        "after": result["actions"][3:],
        **{
            k: result[k]
            for k in (
                "effect_count",
                "receipt_visible",
                "ledger_verified",
                "invalid_arguments",
                "blocked_count",
            )
        },
    }
