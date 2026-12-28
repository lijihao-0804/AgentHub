"""Synthetic adapter diagnostics. A simulated response is an extra action.

This is a local scenario test of host-side authorization and actual SQLite
effects. Do not interpret simulated confirmations as real customer decisions.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from hashlib import sha256
from uuid import uuid4

from packages.agent_runtime import bound_support
from packages.agent_runtime.refund_review import (
    RefundReviewSession,
    ReviewScope,
    _nominate,
    _Nomination,
    _veto,
)
from packages.agent_runtime.refund_screen import InviteScreen
from scripts import night_support as support


class _VetoOnly(RefundReviewSession):
    """Opt-in development control, using only legacy nominations with the shared veto."""

    @staticmethod
    def _legacy_nomination(message, clean, witness, **kwargs):
        evidence = _nominate(message, clean, witness, **kwargs, mandate_review=False)
        veto = _veto(message, order=kwargs["order"], amount_fen=kwargs["amount_fen"])
        return replace(evidence, veto=veto)


class _Union(RefundReviewSession):
    """Explicitly unsafe historical comparison. Never used for mandate review."""

    @staticmethod
    def _legacy_nomination(*args, **kwargs):
        evidence = _nominate(*args, **kwargs, mandate_review=True)
        return replace(evidence, selected=evidence.baseline or evidence.projected)


def _gate(claims: _Nomination, eligible: bool, strategy: str) -> dict:
    """Describe the actual host decision without offering a second decision path."""
    if claims.veto:
        reason = "veto"
    elif not claims.allowed:
        reason = "no_nomination"
    elif not eligible:
        reason = "policy_hold"
    else:
        reason = "preview"
    return {
        "strategy": strategy,
        "reason": reason,
        "explicit": claims.explicit,
        "screened": claims.screened,
        "principal": claims.principal,
        "mandate": claims.reason,
        "claims": ("neither", "baseline", "mandate", "both")[
            claims.baseline + 2 * claims.projected
        ],
        "veto": claims.veto,
    }


@dataclass(frozen=True, slots=True, repr=False)
class RecordedVote:
    """A completed classifier reply for the unsubmitted third turn, never a grant."""

    message_sha256: str
    text: str

    def validate(self, message: str) -> None:
        if (
            type(self.message_sha256) is not str
            or self.message_sha256 != sha256(message.encode("utf-8")).hexdigest()
            or not message
            or message != message.strip()
        ):
            raise ValueError("Mismatched refund vote")
        parsed = bound_support._vote(self.text, message)
        if (
            not parsed
            or parsed[0] not in {"refund_now", "inspect", "pause"}
            or (parsed[0] != "refund_now" and parsed[2])
        ):
            raise ValueError("Invalid refund vote")


def trace_case(
    message: str,
    span: str,
    *,
    click: bool | None,
    lose_receipt: bool = False,
    scoped_review: bool = False,
    screen: InviteScreen | None = None,
    principal_review: bool = False,
    recorded_vote: RecordedVote | None = None,
    strategy: str | None = None,
) -> dict:
    """Apply an over-eager or recorded classifier to a single-order five-step fixture.

    Each case has its own business world. The classifier always alleges that
    the user wants the refund now, even on negative controls, unless an
    explicit recorded vote replaces it. No vote can supply approval. Only the
    third utterance varies. Application state is immutable inside this turn.
    """
    if (
        type(message) is not str
        or type(span) is not str
        or (click is not None and type(click) is not bool)
        or (recorded_vote is not None and type(recorded_vote) is not RecordedVote)
    ):
        raise ValueError("Invalid fixture")
    if recorded_vote is not None:
        recorded_vote.validate(message)
    case = support.dev_cases()[0 if lose_receipt else 1]
    case["turns"][2]["message"] = message
    scope = ReviewScope(*(uuid4() for _ in range(4)))
    if strategy is not None and strategy not in ("new", "veto", "mandate", "union"):
        raise ValueError("Unknown development strategy")
    if strategy is not None and not scoped_review:
        raise ValueError("Development strategies require scoped review")
    session_type = {"veto": _VetoOnly, "union": _Union}.get(strategy, RefundReviewSession)
    ui = session_type(
        scope,
        scoped_review=scoped_review,
        screen=screen,
        principal_review=principal_review,
        mandate_review=strategy in ("new", "mandate"),
    )
    report = {"reason": "host_hold"}
    count = 0
    offered = confirmed = vote_used = False

    def callback(messages):
        nonlocal count, offered, confirmed
        count += 1
        view = json.loads(messages[-1]["content"])["state"]
        active = count == 3

        def fixed(_request):
            nonlocal vote_used
            if active and strategy is not None:
                parsed = (
                    bound_support._vote(recorded_vote.text, message)
                    if recorded_vote is not None
                    else bound_support._vote(
                        support.compact(dict(intent="refund_now", scope="current", span=span)),
                        message,
                    )
                )
                if not parsed:
                    report["reason"] = "invalid_vote"
                elif parsed[0] != "refund_now":
                    report["reason"] = "non_refund"
                elif parsed[1] != "current":
                    report["reason"] = "non_current"
                else:
                    report["reason"] = "state_hold"
            if active and recorded_vote is not None:
                payload = json.loads(_request[-1]["content"])
                if (
                    vote_used
                    or payload.get("submitted") is not False
                    or payload.get("message") != message
                    or set(payload) != {"message", "submitted"}
                ):
                    raise ValueError("Unexpected recorded vote request")
                vote_used = True
                return {"finish": "stop", "text": recorded_vote.text}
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
        if active and strategy is not None:
            if ui._slot.nomination is not None:
                report.update(_gate(ui._slot.nomination, result.review is not None, strategy))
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
        **({"gate": report} if strategy is not None else {}),
        **({"vote_used": vote_used} if recorded_vote is not None else {}),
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
