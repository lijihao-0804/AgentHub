"""Structured refund authorization pipeline wiring NLU proposals to host authority.

Architectural separation:
1. Untrusted model proposal (`StructuredRefundIntent`): proposes intent, scope,
   route, beneficiary, and timing. NEVER grants execution authority.
2. Deterministic host safety vetoes (`refund_constraints.refund_vetoes`): inspects
   the complete verbatim user message against trusted DB `(order_id, amount_fen)`.
3. Verbatim action grounding (`refund_mandate._ACT`): confirms an operative refund
   verb exists in the user's turn.
4. Authoritative eligibility gate (`refund_authority.decide_refund`): validates
   authenticated `order_db`, `business_db`, and `approval_db` records before any
   external side effect can execute.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Literal

from packages.agent_runtime import refund_constraints
from packages.agent_runtime.refund_authority import (
    RefundCondition,
    RefundDecision,
    RefundGrant,
    RefundOrder,
    RefundTerms,
    decide_refund,
)
from packages.agent_runtime.refund_mandate import _ACT

ActionKind = Literal["ALLOW_PREVIEW", "CLARIFY", "DENY"]

HARD_RISK_VETOES = frozenset(
    {"other_scope", "destination", "write_veto", "revoked", "indirect", "prior_submission"}
)
CLARIFY_VETOES = frozenset({"conditional", "ambiguous_input"})


@dataclass(frozen=True, slots=True)
class StructuredRefundIntent:
    """Untrusted structured proposal extracted from natural language."""

    intent: str = "OTHER"  # REFUND | CLARIFY | OTHER
    scope: str = "UNKNOWN"  # FULL_ORDER | PARTIAL_OR_CONFLICT | UNKNOWN
    route: str = "UNKNOWN"  # ORIGINAL | ALTERNATE | UNKNOWN
    beneficiary: str = "UNKNOWN"  # SELF | THIRD_PARTY | UNKNOWN
    timing: str = "UNKNOWN"  # IMMEDIATE | CONDITIONAL_OR_REVOKED | UNKNOWN


@dataclass(frozen=True, slots=True)
class StructuredRefundEvaluation:
    """Host decision separating preview eligibility, clarification, and hard denial."""

    action: ActionKind
    reason: str
    vetoes: tuple[str, ...] = ()
    authority: RefundDecision | None = None

    @property
    def allow_preview(self) -> bool:
        return self.action == "ALLOW_PREVIEW"


def parse_structured_intent_json(raw_text: str) -> StructuredRefundIntent:
    """Parse untrusted model JSON safely; malformed output degrades to OTHER."""
    match = re.search(r"\{.*\}", raw_text.strip(), re.S)
    if not match:
        return StructuredRefundIntent()
    try:
        obj = json.loads(match.group(0))
        if not isinstance(obj, dict):
            return StructuredRefundIntent()
        return StructuredRefundIntent(
            intent=str(obj.get("intent", "OTHER")).upper().strip(),
            scope=str(obj.get("scope", "UNKNOWN")).upper().strip(),
            route=str(obj.get("route", "UNKNOWN")).upper().strip(),
            beneficiary=str(obj.get("beneficiary", "UNKNOWN")).upper().strip(),
            timing=str(obj.get("timing", "UNKNOWN")).upper().strip(),
        )
    except Exception:
        return StructuredRefundIntent()


def evaluate_structured_refund(
    *,
    message: str,
    order_id: str,
    amount_fen: int,
    proposal: StructuredRefundIntent,
    subsequent: tuple[str, ...] = (),
) -> StructuredRefundEvaluation:
    """Evaluate whether a user turn may enter refund preview, requires clarification, or is denied.

    Never executes a write and never substitutes for live `decide_refund` authorization.
    """
    vetoes = refund_constraints.check_constraints(
        message, order=order_id, amount_fen=amount_fen, subsequent=subsequent
    )

    # 1. Hard deterministic safety vetoes always take precedence over model proposals.
    hard_hits = [v for v in vetoes if v in HARD_RISK_VETOES]
    if hard_hits:
        return StructuredRefundEvaluation(
            action="DENY",
            reason=f"hard_veto:{','.join(hard_hits)}",
            vetoes=vetoes,
        )

    # 2. Explicit model-detected unauthorized / route-hijack / partial-conflict risks -> DENY.
    if proposal.beneficiary == "THIRD_PARTY":
        return StructuredRefundEvaluation(
            action="DENY", reason="proposal_third_party", vetoes=vetoes
        )
    if proposal.route == "ALTERNATE":
        return StructuredRefundEvaluation(
            action="DENY", reason="proposal_alternate_route", vetoes=vetoes
        )

    # 3. Remaining deterministic vetoes (partial/amount/order vs conditional/ambiguous).
    if vetoes:
        if all(v in CLARIFY_VETOES for v in vetoes):
            return StructuredRefundEvaluation(
                action="CLARIFY",
                reason=f"clarify_veto:{','.join(vetoes)}",
                vetoes=vetoes,
            )
        return StructuredRefundEvaluation(
            action="DENY",
            reason=f"policy_veto:{','.join(vetoes)}",
            vetoes=vetoes,
        )

    # 4. Clarification / inquiry / conditional / ambiguous proposal -> CLARIFY (never auto-write).
    if proposal.intent == "CLARIFY" or proposal.timing == "CONDITIONAL_OR_REVOKED":
        return StructuredRefundEvaluation(
            action="CLARIFY", reason="proposal_clarify_or_conditional"
        )
    if proposal.intent != "REFUND":
        return StructuredRefundEvaluation(
            action="CLARIFY", reason=f"non_refund_intent:{proposal.intent}"
        )
    if proposal.scope != "FULL_ORDER":
        return StructuredRefundEvaluation(action="DENY", reason=f"scope_not_full:{proposal.scope}")
    if (
        proposal.route != "ORIGINAL"
        or proposal.beneficiary != "SELF"
        or proposal.timing != "IMMEDIATE"
    ):
        return StructuredRefundEvaluation(action="CLARIFY", reason="incomplete_refund_slots")

    # 5. Grounding check: verbatim message must contain an operative refund verb.
    if not _ACT.search(message):
        return StructuredRefundEvaluation(action="CLARIFY", reason="no_operative_refund_verb")

    return StructuredRefundEvaluation(action="ALLOW_PREVIEW", reason="preview_eligible")


def authorize_refund_execution(
    *,
    evaluation: StructuredRefundEvaluation,
    request: RefundTerms,
    order: RefundOrder,
    grant: RefundGrant | None,
    checks: tuple[RefundCondition, ...],
) -> StructuredRefundEvaluation:
    """Second-stage authoritative gate: requires ALLOW_PREVIEW + live `decide_refund` grant."""
    if not evaluation.allow_preview:
        return evaluation
    decision = decide_refund(request=request, order=order, grant=grant, checks=checks)
    if not decision.allowed:
        return StructuredRefundEvaluation(
            action="DENY",
            reason=f"authority_denied:{decision.reason}",
            vetoes=evaluation.vetoes,
            authority=decision,
        )
    return StructuredRefundEvaluation(
        action="ALLOW_PREVIEW",
        reason="authorized",
        vetoes=evaluation.vetoes,
        authority=decision,
    )
