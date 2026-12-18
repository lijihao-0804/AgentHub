"""Explicit opt-in support write policy for confirmation timing and issue reuse."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from packages.support.order_ownership import (
    CUSTOMER_SCOPE_MISMATCH,
    CUSTOMER_VERIFICATION_REQUIRED,
    ORDER_INTENT_CANCELLED,
    ORDER_INTENT_SUPERSEDED,
    ORDER_OWNERSHIP_MISMATCH,
)
from packages.support.structured_state import IntentEvidence, StructuredSupportState

WRITE_CONFIRMATION_REQUIRED = "WRITE_CONFIRMATION_REQUIRED"
EXISTING_TICKET_REUSE_REQUIRED = "EXISTING_TICKET_REUSE_REQUIRED"
SUPPORT_WRITE_GUARD_VERSION = "support-write-guard-v1"

_REVISABLE_SIGNALS = frozenset({"correction", "replace", "cancel", "only"})
_TERMINAL_INTENT_STATUSES = frozenset({"CANCELLED", "SUPERSEDED"})


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(frozen=True, slots=True)
class SupportWriteDecision:
    allowed: bool
    failure_code: str | None = None
    safe_message: str | None = None
    cause: str | None = None
    order_id: str | None = None
    intent_status: str | None = None
    existing_ticket_ref: str | None = None

    @classmethod
    def allow(
        cls,
        *,
        cause: str,
        order_id: str | None = None,
        intent_status: str | None = None,
        existing_ticket_ref: str | None = None,
    ) -> SupportWriteDecision:
        return cls(
            allowed=True,
            cause=cause,
            order_id=order_id,
            intent_status=intent_status,
            existing_ticket_ref=existing_ticket_ref,
        )

    @classmethod
    def deny(
        cls,
        *,
        failure_code: str,
        safe_message: str,
        cause: str,
        order_id: str | None = None,
        intent_status: str | None = None,
        existing_ticket_ref: str | None = None,
    ) -> SupportWriteDecision:
        return cls(
            allowed=False,
            failure_code=failure_code,
            safe_message=safe_message,
            cause=cause,
            order_id=order_id,
            intent_status=intent_status,
            existing_ticket_ref=existing_ticket_ref,
        )


class SupportWriteGuard:
    """Block unconfirmed revisions and duplicate open tickets before approval.

    The guard uses only server-observed support state. It runs before an approval
    is created, so a blocked write neither consumes an approval nor reaches the
    action runtime. The action-boundary OrderOwnershipGuard independently revalidates
    the authoritative binding at dispatch.
    """

    def __init__(
        self,
        *,
        state: StructuredSupportState,
        require_final_confirmation: bool = True,
        tool_identity: str = "create_ticket",
        order_argument: str = "order_id",
        issue_argument: str = "subject",
        policy_version: str = SUPPORT_WRITE_GUARD_VERSION,
    ) -> None:
        self._state = state
        self._require_final_confirmation = require_final_confirmation
        self._tool_identity = tool_identity
        self._order_argument = order_argument
        self._issue_argument = issue_argument
        self._policy_version = policy_version

    def check(
        self,
        *,
        context: Any,
        agent_run_id: UUID | str | None,
        definition: Any,
        arguments: Mapping[str, Any],
    ) -> SupportWriteDecision:
        if getattr(definition, "identity", None) != self._tool_identity:
            return SupportWriteDecision.allow(
                cause="not_applicable", intent_status="NOT_APPLICABLE"
            )
        if str(getattr(context, "workspace_id", "")) != self._state.workspace_id:
            return SupportWriteDecision.deny(
                failure_code=CUSTOMER_SCOPE_MISMATCH,
                safe_message="The verified support scope does not match this workspace.",
                cause="workspace_not_owned",
            )

        order_id = _optional_text(arguments.get(self._order_argument))
        intent_status = self._state.intent_status(order_id) if order_id else "UNKNOWN"
        if order_id is None:
            return self._record(
                run_id=agent_run_id,
                order_id=None,
                intent_status=intent_status,
                decision=SupportWriteDecision.allow(
                    cause="order_id_missing_deferred_to_schema",
                    intent_status=intent_status,
                ),
            )
        if intent_status in _TERMINAL_INTENT_STATUSES:
            return self._record(
                run_id=agent_run_id,
                order_id=order_id,
                intent_status=intent_status,
                decision=SupportWriteDecision.deny(
                    failure_code=(
                        ORDER_INTENT_CANCELLED
                        if intent_status == "CANCELLED" else ORDER_INTENT_SUPERSEDED
                    ),
                    safe_message="The order intent was cancelled or replaced.",
                    cause="terminal_intent",
                    order_id=order_id,
                    intent_status=intent_status,
                ),
            )

        verified = self._state.verified_customer
        if verified is None:
            return SupportWriteDecision.deny(
                failure_code=CUSTOMER_VERIFICATION_REQUIRED,
                safe_message="Verify the customer before creating a ticket.",
                cause="customer_not_verified",
            )
        if arguments.get("customer_ref") != verified.customer_ref:
            return SupportWriteDecision.deny(
                failure_code=CUSTOMER_SCOPE_MISMATCH,
                safe_message="The request is outside the verified customer scope.",
                cause="customer_reference_mismatch",
            )
        if all(order.order_id != order_id for order in self._state.known_orders):
            return SupportWriteDecision.deny(
                failure_code=ORDER_OWNERSHIP_MISMATCH,
                safe_message="The order is outside the verified customer scope.",
                cause="order_not_owned",
            )

        confirmation = self._evaluate_confirmation(
            order_id=order_id,
            intent_status=intent_status,
        )
        if confirmation is not None:
            return self._record(
                run_id=agent_run_id,
                order_id=order_id,
                intent_status=intent_status,
                decision=confirmation,
            )

        issue = self._state.evaluate_ticket_issue(
            order_id=order_id,
            subject=arguments.get(self._issue_argument),
        )
        if issue.decision == "REUSE_EXISTING":
            decision = SupportWriteDecision.deny(
                failure_code=EXISTING_TICKET_REUSE_REQUIRED,
                safe_message=(
                    f"An open ticket {issue.ticket_ref} already covers this order and issue. "
                    "Reuse the existing ticket instead of creating a duplicate."
                ),
                cause="ticket_issue_reuse",
                order_id=order_id,
                intent_status=intent_status,
                existing_ticket_ref=issue.ticket_ref,
            )
        else:
            decision = SupportWriteDecision.allow(
                cause=f"ticket_issue_{issue.decision.lower()}",
                order_id=order_id,
                intent_status=intent_status,
                existing_ticket_ref=issue.ticket_ref,
            )
        return self._record(
            run_id=agent_run_id,
            order_id=order_id,
            intent_status=intent_status,
            decision=decision,
        )

    def _record(
        self,
        *,
        run_id: UUID | str | None,
        order_id: str | None,
        intent_status: str | None,
        decision: SupportWriteDecision,
    ) -> SupportWriteDecision:
        self._state.record_write_policy_decision(
            run_id=run_id,
            tool_identity=self._tool_identity,
            order_id=order_id,
            allowed=decision.allowed,
            failure_code=decision.failure_code,
            cause=decision.cause,
            intent_status=intent_status,
            existing_ticket_ref=decision.existing_ticket_ref,
            policy_version=self._policy_version,
        )
        return decision

    def _latest_actionable_evidence(self) -> IntentEvidence | None:
        for evidence in reversed(self._state.intent_evidence):
            if "status_question" in evidence.signals:
                continue
            return evidence
        return None

    def _evaluate_confirmation(
        self,
        *,
        order_id: str,
        intent_status: str,
    ) -> SupportWriteDecision | None:
        if not self._require_final_confirmation:
            return None
        evidence = self._latest_actionable_evidence()
        if evidence is None:
            return None
        signals = set(evidence.signals)
        active_ids = self._state.active_order_ids
        has_intent_context = bool(
            evidence.active_before
            or evidence.active_after
            or evidence.mentioned_order_ids
            or evidence.cancelled_by_turn
            or evidence.superseded_by_turn
            or active_ids
        )
        if not has_intent_context:
            return None

        confirmed = self._is_final_confirmation(
            evidence=evidence,
            order_id=order_id,
            intent_status=intent_status,
        )
        revisable = bool(signals & _REVISABLE_SIGNALS)
        if signals == {"cancel"} and order_id not in evidence.cancelled_by_turn:
            revisable = False
        if revisable and not confirmed:
            return SupportWriteDecision.deny(
                failure_code=WRITE_CONFIRMATION_REQUIRED,
                safe_message=(
                    "A previous correction, replacement, cancellation, or scope change "
                    "has not been confirmed. Ask the user to confirm the final order and "
                    "issue before creating a ticket."
                ),
                cause="revisable_request_not_confirmed",
                order_id=order_id,
                intent_status=intent_status,
            )
        if (
            len(active_ids) > 1
            and not confirmed
            and ("additive" in signals or not evidence.mentioned_order_ids)
        ):
            return SupportWriteDecision.deny(
                failure_code=WRITE_CONFIRMATION_REQUIRED,
                safe_message=(
                    "Multiple active order intents exist. Ask the user to confirm which "
                    "order should receive the ticket before creating it."
                ),
                cause="multiple_active_orders",
                order_id=order_id,
                intent_status=intent_status,
            )
        return None

    @staticmethod
    def _is_final_confirmation(
        *,
        evidence: IntentEvidence,
        order_id: str,
        intent_status: str,
    ) -> bool:
        if intent_status != "ACTIVE":
            return False
        signals = set(evidence.signals)
        if "confirm" in signals:
            if not evidence.mentioned_order_ids or order_id in evidence.mentioned_order_ids:
                return True
        if (
            "only" in signals
            and order_id in evidence.mentioned_order_ids
            and "correction" not in signals
            and "replace" not in signals
        ):
            return True
        return False


__all__ = [
    "EXISTING_TICKET_REUSE_REQUIRED",
    "SUPPORT_WRITE_GUARD_VERSION",
    "SupportWriteDecision",
    "SupportWriteGuard",
    "WRITE_CONFIRMATION_REQUIRED",
]
