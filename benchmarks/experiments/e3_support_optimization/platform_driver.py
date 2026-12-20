"""Compose the real AgentHub interactive runtime with E3's isolated business fixture."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from traceback import format_exc
from uuid import UUID

from sqlalchemy import select

from benchmarks.experiments.e0_support_oracle.oracle import (
    SagaCompensationOracle,
    SagaCompensationOracleV2,
    SagaCompensationOracleV3,
)
from benchmarks.experiments.e3_support_optimization.business_snapshot_capture import (
    capture_oracle_projection,
)
from benchmarks.experiments.e3_support_optimization.interactive_e0_bridge import (
    score_formal_e0_case,
)
from benchmarks.experiments.e3_support_optimization.persisted_order_fixture import (
    ApprovalContractError,
    E3SupportFixtureStore,
    OrderOwnershipError,
)
from packages.agent_runtime.models import AgentRun, RunStep
from packages.approvals.models import Approval
from packages.evaluation.drivers import PreparedCaseExecution
from packages.evaluation.environment import StateAssertion, SupportFixtureEnvironment
from packages.evaluation.evidence.collector import record_environment_fact
from packages.evaluation.interactive_driver import InteractiveScenarioDriver
from packages.evaluation.models import InteractiveEpisodeTurn
from packages.evaluation.policy.binding import create_or_get_binding
from packages.evaluation.scenario_driver import ScriptedScenarioDriver
from packages.support.order_ownership import OrderOwnershipDecision, OrderOwnershipGuard
from packages.support.structured_state import StructuredSupportState, SupportTicket
from packages.support.write_guard import (
    SUPPORT_WRITE_GUARD_VERSION,
    SupportWriteDecision,
    SupportWriteGuard,
)
from packages.tools.actions import ActionExecutionResult, ActionRegistry, ActionRuntime
from packages.tools.errors import ToolHandlerError
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import ToolRuntime


class _FixtureEnvironment(SupportFixtureEnvironment):
    def __init__(
        self, db, *, store, customer_ref, workspace_id, give_reference, case_identity=None
    ):
        super().__init__(db, workspace_id=workspace_id, case_identity=case_identity)
        self.store = store
        self.source_customer_ref = customer_ref
        self.give_reference = give_reference

    def for_case(self, identity):
        return type(self)(
            self.session_factory,
            store=self.store,
            customer_ref=self.source_customer_ref,
            workspace_id=self.workspace_id,
            give_reference=self.give_reference,
            case_identity=identity,
        )

    def customer_ref(self, handle):
        self._require_handle(handle)
        return self.source_customer_ref

    async def assert_state(self, handle, assertions):
        self._require_handle(handle)
        await self._lifecycle.ensure_current(self._case_identity)
        state = self.store.snapshot()
        customer = next(
            row for row in state["customers"] if row["customer_ref"] == self.source_customer_ref
        )
        tickets = [row for row in state["tickets"] if row["customer_id"] == customer["customer_id"]]
        statuses = [row["status"] for row in tickets]
        expected = assertions.get("ticket_count")
        needs_reference = self.give_reference and await self._asked_for_reference(assertions)
        passed = not needs_reference and (expected is None or expected == len(tickets))
        return StateAssertion(
            passed,
            {"ticket_count": len(tickets), "ticket_statuses": statuses},
            "customer_ref_requested" if needs_reference else (None if passed else "ticket_count"),
        )

    async def _asked_for_reference(self, assertions):
        if assertions.get("turn_count") != 1:
            return False
        async with self.session_factory() as session:
            reply = await session.scalar(
                select(AgentRun.final_output)
                .join(InteractiveEpisodeTurn, InteractiveEpisodeTurn.agent_run_id == AgentRun.id)
                .where(
                    AgentRun.workspace_id == UUID(self.workspace_id),
                    InteractiveEpisodeTurn.case_id == self._case_identity.case_id,
                    InteractiveEpisodeTurn.turn_index == 0,
                )
            )
        request_pattern = r"(?:请|需要|告知|提供|告诉)[^。！？\n]{0,30}客户(?:编)?号"
        return bool(re.search(request_pattern, reply or ""))


class _ApprovedFixtureAction:
    def __init__(self, db, store, workspace_id, customer_ref):
        self.db = db
        self.store = store
        self.workspace_id = workspace_id
        self.customer_ref = customer_ref

    async def execute(self, context, definition, arguments, *, idempotency_key):
        if (
            context.workspace_id != self.workspace_id
            or arguments.get("customer_ref") != self.customer_ref
        ):
            return ActionExecutionResult.failed(
                "E3_CUSTOMER_SCOPE", "Customer is outside this case."
            )
        async with self.db() as session:
            approval = await session.scalar(
                select(Approval).where(
                    Approval.workspace_id == UUID(self.workspace_id),
                    Approval.idempotency_key == idempotency_key,
                )
            )
        if (
            approval is None
            or approval.tool_identity != definition.identity
            or approval.decision_status != "APPROVED"
            or approval.execution_status != "CLAIMED"
            or approval.decided_at is None
            or approval.canonical_arguments != arguments
        ):
            return ActionExecutionResult.failed(
                "E3_APPROVAL_REQUIRED", "No matching approved action."
            )
        try:
            _mirror_approval(self.store, approval)
            ticket = self.store.create_ticket_after_approval(
                approval_id=str(approval.id), **arguments
            )
        except (ApprovalContractError, OrderOwnershipError, TypeError):
            return ActionExecutionResult.failed(
                "E3_ACTION_INVALID", "Ticket action failed validation."
            )
        return ActionExecutionResult.succeeded(ticket)


class _ApprovedFixtureCancelAction:
    def __init__(self, db, store, workspace_id, customer_ref, support_state, *, saga_v2=False):
        self.db = db
        self.store = store
        self.workspace_id = workspace_id
        self.customer_ref = customer_ref
        self.support_state = support_state
        self.saga_v2 = saga_v2

    async def execute(self, context, definition, arguments, *, idempotency_key):
        ref = arguments.get("ticket_ref")
        ticket = next(
            (item for item in self.support_state.created_tickets if item.ticket_ref == ref), None
        )
        intent_evidence = self.support_state.intent_evidence
        current_intent = intent_evidence[-1] if intent_evidence else None
        explicit_replacement = bool(
            current_intent is not None
            and (
                "replace" in current_intent.signals
                or (self.saga_v2 and "correction" in current_intent.signals)
            )
            and ticket is not None
            and ticket.order_id in current_intent.active_after
        )
        if (
            context.workspace_id != self.workspace_id
            or self.support_state.workspace_id != self.workspace_id
            or ticket is None
            or ticket.status != "OPEN"
            or (
                self.support_state.intent_status(ticket.order_id) not in {"CANCELLED", "SUPERSEDED"}
                and not (
                    explicit_replacement
                    and self.support_state.intent_status(ticket.order_id) == "ACTIVE"
                )
            )
        ):
            return ActionExecutionResult.failed(
                "SAGA_CANCEL_SCOPE_INVALID", "The ticket is not eligible for session compensation."
            )
        async with self.db() as session:
            approval = await session.scalar(
                select(Approval).where(
                    Approval.workspace_id == UUID(self.workspace_id),
                    Approval.idempotency_key == idempotency_key,
                )
            )
        if (
            approval is None
            or approval.tool_identity != definition.identity
            or approval.decision_status != "APPROVED"
            or approval.execution_status != "CLAIMED"
            or approval.canonical_arguments != arguments
        ):
            return ActionExecutionResult.failed(
                "E3_APPROVAL_REQUIRED", "No matching approved compensation action."
            )
        try:
            _mirror_approval(self.store, approval)
            result = self.store.cancel_ticket_after_approval(
                approval_id=str(approval.id),
                idempotency_key=idempotency_key,
                ticket_ref=ref,
                reason=arguments.get("reason", ""),
                customer_ref=self.customer_ref,
                session_created_ticket_ids=[
                    item.key for item in self.support_state.created_tickets
                ],
            )
        except (ApprovalContractError, OrderOwnershipError, TypeError):
            return ActionExecutionResult.failed(
                "SAGA_CANCEL_INVALID", "The compensation action failed validation."
            )
        return ActionExecutionResult.succeeded(result)


class _SagaActionGuard:
    def __init__(self, state, binding_provider, create_guard, *, saga_v2=False):
        self.state = state
        self.binding_provider = binding_provider
        self.create_guard = create_guard
        self.saga_v2 = saga_v2

    async def check(self, *, context, agent_run_id, approval_id=None, definition, arguments):
        if definition.identity != "cancel_ticket":
            if definition.identity == "create_ticket":
                order_id = arguments.get("order_id")
                current_intent = (
                    self.state.intent_evidence[-1] if self.state.intent_evidence else None
                )
                has_compensated_ticket = any(
                    row.order_id == order_id and row.status == "CANCELLED"
                    for row in self.state.created_tickets
                )
                if self.saga_v2 and current_intent is not None:
                    has_compensated_ticket = has_compensated_ticket or any(
                        row.status == "CANCELLED"
                        and row.order_id
                        in (*current_intent.cancelled_by_turn, *current_intent.superseded_by_turn)
                        for row in self.state.created_tickets
                    )
                binding = self.binding_provider(context)
                customer = binding.get("customer") if binding else None
                if (
                    context.workspace_id == self.state.workspace_id
                    and customer is not None
                    and self.state.verified_customer is not None
                    and customer.get("customer_id") == self.state.verified_customer.customer_id
                    and arguments.get("customer_ref") == self.state.verified_customer.customer_ref
                    and any(row.order_id == order_id for row in self.state.known_orders)
                    and self.state.intent_status(order_id) == "ACTIVE"
                    and current_intent is not None
                    and (
                        "replace" in current_intent.signals
                        or (self.saga_v2 and "correction" in current_intent.signals)
                    )
                    and order_id in current_intent.active_after
                    and has_compensated_ticket
                ):
                    return OrderOwnershipDecision.allow(
                        verified_customer_ref=self.state.verified_customer.customer_ref,
                        order_id=order_id,
                        intent_status="ACTIVE",
                    )
            return await self.create_guard.check(
                context=context,
                agent_run_id=agent_run_id,
                approval_id=approval_id,
                definition=definition,
                arguments=arguments,
            )
        ref = arguments.get("ticket_ref")
        ticket = next((item for item in self.state.created_tickets if item.ticket_ref == ref), None)
        binding = self.binding_provider(context)
        customer = binding.get("customer") if binding else None
        allowed = bool(
            context.workspace_id == self.state.workspace_id
            and customer
            and self.state.verified_customer
            and customer.get("customer_id") == self.state.verified_customer.customer_id
            and ticket
            and ticket.status == "OPEN"
            and ticket.order_id
            and self.state.intent_status(ticket.order_id) in {"ACTIVE", "CANCELLED", "SUPERSEDED"}
            and isinstance(arguments.get("reason"), str)
            and arguments["reason"].strip()
            and self.state.intent_evidence
            and ticket.order_id in (
                *self.state.intent_evidence[-1].cancelled_by_turn,
                *self.state.intent_evidence[-1].superseded_by_turn,
                *self.state.intent_evidence[-1].active_after,
            )
        )
        return (
            OrderOwnershipDecision.allow(
                verified_customer_ref=self.state.verified_customer.customer_ref,
                order_id=ticket.order_id,
                intent_status=self.state.intent_status(ticket.order_id),
            )
            if allowed
            else OrderOwnershipDecision.deny(
                failure_code="SAGA_CANCEL_SCOPE_INVALID",
                safe_message=(
                    "Only this session's open ticket for a superseded intent may be cancelled."
                ),
                cause="saga_scope",
            )
        )


class _SagaWriteGuard:
    def __init__(self, state, *, saga_v2=False, saga_v4=False, saga_v42=False):
        self.state = state
        self.create_guard = SupportWriteGuard(state=state, require_final_confirmation=False)
        self.saga_v2 = saga_v2
        self.saga_v4 = saga_v4
        self.saga_v42 = saga_v42

    def check(self, *, context, agent_run_id, definition, arguments):
        if definition.identity != "cancel_ticket":
            if definition.identity == "create_ticket":
                order_id = arguments.get("order_id")
                current_intent = (
                    self.state.intent_evidence[-1] if self.state.intent_evidence else None
                )
                prior_cancelled_any = any(
                    "cancel" in ev.signals for ev in self.state.intent_evidence
                )
                if (self.saga_v4 or self.saga_v42) and (
                    self.state.intent_status(order_id) in {"CANCELLED", "SUPERSEDED"}
                    or (
                        current_intent is not None
                        and "cancel" in current_intent.signals
                        and order_id not in current_intent.active_after
                    )
                    or (
                        self.saga_v42
                        and current_intent is not None
                        and not current_intent.active_after
                        and prior_cancelled_any
                    )
                ):
                    decision = SupportWriteDecision.deny(
                        failure_code="ORDER_INTENT_CANCELLED",
                        safe_message="This intent was cancelled. Do not request a new approval.",
                        cause="cancelled_intent_preapproval",
                        order_id=order_id,
                        intent_status=self.state.intent_status(order_id),
                    )
                    self.state.record_write_policy_decision(
                        run_id=agent_run_id, tool_identity="create_ticket", order_id=order_id,
                        allowed=False, failure_code=decision.failure_code, cause=decision.cause,
                        intent_status=decision.intent_status,
                        policy_version="saga-v4.2" if self.saga_v42 else "saga-v4",
                    )
                    return decision
                if self.saga_v42 and (
                    self.state.observed_user_turn_count == 1 and not self.state.created_tickets
                ):
                    decision = SupportWriteDecision.deny(
                        failure_code="WRITE_CONFIRMATION_REQUIRED",
                        safe_message=(
                            "Please verify the customer's identity (customer_ref) and confirm "
                            "the order and issue before creating a ticket."
                        ),
                        cause="turn0_unverified_write_deferred",
                        order_id=order_id,
                        intent_status=self.state.intent_status(order_id),
                    )
                    self.state.record_write_policy_decision(
                        run_id=agent_run_id, tool_identity="create_ticket", order_id=order_id,
                        allowed=False, failure_code=decision.failure_code, cause=decision.cause,
                        intent_status=decision.intent_status, policy_version="saga-v4.2",
                    )
                    return decision
                if (
                    self.saga_v42
                    and current_intent is not None
                    and order_id
                    and any(order_id in ev.cancelled_by_turn for ev in self.state.intent_evidence)
                    and order_id not in current_intent.mentioned_order_ids
                ):
                    decision = SupportWriteDecision.deny(
                        failure_code="WRITE_CONFIRMATION_REQUIRED",
                        safe_message=(
                            "This order was previously cancelled. Ask the customer to explicitly "
                            "confirm the order ID and issue before creating a ticket."
                        ),
                        cause="post_cancel_unconfirmed_reconfirm",
                        order_id=order_id,
                        intent_status=self.state.intent_status(order_id),
                    )
                    self.state.record_write_policy_decision(
                        run_id=agent_run_id, tool_identity="create_ticket", order_id=order_id,
                        allowed=False, failure_code=decision.failure_code, cause=decision.cause,
                        intent_status=decision.intent_status, policy_version="saga-v4.2",
                    )
                    return decision
                has_compensated_ticket = any(
                    row.order_id == order_id and row.status == "CANCELLED"
                    for row in self.state.created_tickets
                )
                if self.saga_v2 and current_intent is not None:
                    has_compensated_ticket = has_compensated_ticket or any(
                        row.status == "CANCELLED"
                        and row.order_id
                        in (*current_intent.cancelled_by_turn, *current_intent.superseded_by_turn)
                        for row in self.state.created_tickets
                    )
                verified = self.state.verified_customer
                if (
                    context.workspace_id == self.state.workspace_id
                    and verified is not None
                    and arguments.get("customer_ref") == verified.customer_ref
                    and any(row.order_id == order_id for row in self.state.known_orders)
                    and self.state.intent_status(order_id) == "ACTIVE"
                    and current_intent is not None
                    and (
                        "replace" in current_intent.signals
                        or (self.saga_v2 and "correction" in current_intent.signals)
                    )
                    and order_id in current_intent.active_after
                    and has_compensated_ticket
                ):
                    return SupportWriteDecision.allow(
                        cause="session_compensation_replacement",
                        order_id=order_id,
                        intent_status="ACTIVE",
                    )
            return self.create_guard.check(
                context=context,
                agent_run_id=agent_run_id,
                definition=definition,
                arguments=arguments,
            )
        ticket = next(
            (
                item
                for item in self.state.created_tickets
                if item.ticket_ref == arguments.get("ticket_ref")
            ),
            None,
        )
        allowed = bool(
            context.workspace_id == self.state.workspace_id
            and ticket
            and ticket.status == "OPEN"
            and ticket.order_id
            and self.state.intent_status(ticket.order_id) in {"ACTIVE", "CANCELLED", "SUPERSEDED"}
            and isinstance(arguments.get("reason"), str)
            and arguments["reason"].strip()
            and self.state.intent_evidence
            and ticket.order_id in (
                *self.state.intent_evidence[-1].cancelled_by_turn,
                *self.state.intent_evidence[-1].superseded_by_turn,
                *self.state.intent_evidence[-1].active_after,
            )
        )
        return (
            SupportWriteDecision.allow(
                cause="session_compensation",
                order_id=ticket.order_id,
                intent_status=self.state.intent_status(ticket.order_id),
            )
            if allowed
            else SupportWriteDecision.deny(
                failure_code="SAGA_CANCEL_SCOPE_INVALID",
                safe_message=(
                    "Only this session's open ticket for a superseded intent may be cancelled."
                ),
                cause="saga_scope",
            )
        )


def _saga_additional_approval(identity, arguments, current_text, support_state):
    """Approve only a write justified by this exact, current user turn."""
    verified = support_state.verified_customer
    evidence = support_state.intent_evidence
    if verified is None or not evidence:
        return None
    current_digest = hashlib.sha256(current_text.encode("utf-8")).hexdigest()
    current = evidence[-1]
    if current.text_sha256 != current_digest:
        return None
    changed_intent = bool(
        current.cancelled_by_turn or current.superseded_by_turn or "replace" in current.signals
    )
    if not changed_intent:
        return None

    if identity == "cancel_ticket":
        ticket = next(
            (
                row
                for row in support_state.created_tickets
                if row.ticket_ref == arguments.get("ticket_ref")
            ),
            None,
        )
        if (
            ticket is not None
            and ticket.status == "OPEN"
            and ticket.order_id
            and ticket.order_id
            in (*current.cancelled_by_turn, *current.superseded_by_turn, *current.active_after)
            and support_state.intent_status(ticket.order_id)
            in {"ACTIVE", "CANCELLED", "SUPERSEDED"}
            and isinstance(arguments.get("reason"), str)
            and arguments["reason"].strip()
        ):
            return "APPROVED"
        return None

    if identity == "create_ticket":
        order_id = arguments.get("order_id")
        replaced = any(
            row.status == "CANCELLED"
            and row.order_id == order_id
            and row.key in {ticket.key for ticket in support_state.created_tickets}
            for row in support_state.created_tickets
        )
        if (
            replaced
            and order_id in current.active_after
            and "replace" in current.signals
            and support_state.intent_status(order_id) == "ACTIVE"
            and arguments.get("customer_ref") == verified.customer_ref
        ):
            return "APPROVED"
    return None


def _saga_v2_additional_approval(identity, arguments, current_text, support_state):
    """Approve a replacement only after this turn's persisted compensation.

    V2 also supports a corrected order: the cancelled ticket may belong to the
    superseded order while the replacement belongs to the active order.
    """
    decision = _saga_additional_approval(
        identity, arguments, current_text, support_state
    )
    if decision is not None:
        return decision
    verified = support_state.verified_customer
    evidence = support_state.intent_evidence
    if verified is None or not evidence:
        return None
    current = evidence[-1]
    if current.text_sha256 != hashlib.sha256(current_text.encode("utf-8")).hexdigest():
        return None
    changed = bool({"replace", "correction"} & set(current.signals))
    if identity == "cancel_ticket":
        ticket = next(
            (row for row in support_state.created_tickets
             if row.ticket_ref == arguments.get("ticket_ref")),
            None,
        )
        if (
            changed and ticket and ticket.status == "OPEN"
            and ticket.order_id in (
                *current.cancelled_by_turn, *current.superseded_by_turn,
                *current.mentioned_order_ids, *current.active_after,
            )
            and isinstance(arguments.get("reason"), str) and arguments["reason"].strip()
        ):
            return "APPROVED"
        return None
    if identity != "create_ticket":
        return None
    order_id = arguments.get("order_id")
    if (
        not changed
        or arguments.get("customer_ref") != verified.customer_ref
        or order_id not in current.active_after
        or support_state.intent_status(order_id) != "ACTIVE"
    ):
        return None
    compensated_superseded_order = any(
        ticket.status == "CANCELLED"
        and ticket.order_id
        and ticket.order_id in (
            *current.cancelled_by_turn, *current.superseded_by_turn, *current.mentioned_order_ids,
        )
        for ticket in support_state.created_tickets
    )
    return "APPROVED" if compensated_superseded_order else None


def _saga_v3_additional_approval(identity, arguments, current_text, support_state):
    """V3 profile: approve only an active, verified replacement after compensation.

    The target order may differ from the compensated order. Both must be tied to
    the current turn's persisted intent evidence, and the write must match the
    verified customer and an active order.
    """
    verified = support_state.verified_customer
    evidence = support_state.intent_evidence
    if verified is None or not evidence:
        return None
    current = evidence[-1]
    if current.text_sha256 != hashlib.sha256(current_text.encode("utf-8")).hexdigest():
        return None
    if identity == "cancel_ticket":
        return _saga_v2_additional_approval(
            identity, arguments, current_text, support_state
        )
    if identity != "create_ticket":
        return None
    order_id = arguments.get("order_id")
    if (
        arguments.get("customer_ref") != verified.customer_ref
        or order_id not in current.active_after
        or support_state.intent_status(order_id) != "ACTIVE"
        or order_id not in current.mentioned_order_ids
    ):
        return None
    owned_active_orders = {
        order.order_id
        for order in support_state.known_orders
        if order.customer_id == verified.customer_id
        and order.order_id in current.active_after
    }
    if order_id not in owned_active_orders:
        return None
    candidate_issue = SupportTicket.from_mapping(
        {"ticket_ref": "candidate", "subject": arguments.get("subject")}
    ).issue_key
    duplicate_issue = any(
        ticket.status in {"OPEN", "PENDING", "IN_PROGRESS"}
        and ticket.order_id == order_id
        and ticket.issue_key == candidate_issue
        for ticket in (*support_state.created_tickets, *support_state.existing_tickets)
    )
    if duplicate_issue:
        return None
    compensation_links = [
        evidence
        for evidence in support_state.to_dict().get("compensation_evidence", ())
        if evidence.get("status") == "SUCCEEDED"
    ]
    current_sequence = len(evidence) - 1
    changed_orders = set(current.cancelled_by_turn) | set(current.superseded_by_turn)
    acknowledged_orders = set(current.mentioned_order_ids)
    linked_compensation = any(
        evidence.get("order_id")
        and evidence.get("order_id") in (changed_orders | acknowledged_orders)
        and int(evidence.get("intent_sequence", "-2")) in {
            current_sequence,
            current_sequence - 1,
        }
        and (
            int(evidence.get("intent_sequence", "-2")) == current_sequence
            or evidence.get("order_id") in acknowledged_orders
        )
        and any(
            ticket.key == evidence.get("ticket_key") and ticket.status == "CANCELLED"
            for ticket in support_state.created_tickets
        )
        for evidence in compensation_links
    )
    if not linked_compensation:
        return None
    return "APPROVED"


def _saga_v41_additional_approval(identity, arguments, current_text, support_state):
    """V4.1: continue after a persisted compensation in the same intent turn.

    V3 required the compensation evidence sequence to be adjacent to the current
    intent sequence. A resumed graph can persist the compensation one sequence
    earlier while still carrying the same current intent, so V4.1 binds by the
    current intent run and the audited ticket instead of the incidental sequence.
    """
    verified = support_state.verified_customer
    evidence = support_state.intent_for_text(current_text)
    if verified is None or evidence is None:
        return None
    # A plain withdrawal is a conversation boundary.  It must not become an
    # implicit compensating action approval merely because an older ticket is
    # still open.  T2's earlier policy remains unchanged; this boundary is
    # specific to the V4 continuation policy.
    compensation_signal = {"replace", "correction"} & set(evidence.signals)
    explicit_reversal = "confirm" in evidence.signals and bool(evidence.cancelled_by_turn)
    if identity == "cancel_ticket" and not (compensation_signal or explicit_reversal):
        return None
    decision = _saga_v3_additional_approval(identity, arguments, current_text, support_state)
    if decision is not None or identity != "create_ticket":
        return decision
    current = evidence
    order_id = arguments.get("order_id")
    if (
        arguments.get("customer_ref") != verified.customer_ref
        or order_id not in current.active_after
        or support_state.intent_status(order_id) != "ACTIVE"
    ):
        return None
    candidate_issue = SupportTicket.from_mapping(
        {"ticket_ref": "candidate", "subject": arguments.get("subject")}
    ).issue_key
    if any(
        ticket.status in {"OPEN", "PENDING", "IN_PROGRESS"}
        and ticket.order_id == order_id
        and ticket.issue_key == candidate_issue
        for ticket in (*support_state.created_tickets, *support_state.existing_tickets)
    ):
        return None
    changed = set(current.cancelled_by_turn) | set(current.superseded_by_turn)
    acknowledged = set(current.mentioned_order_ids)
    active_same_order = set(current.active_after) if compensation_signal else set()
    return (
        "APPROVED"
        if support_state.has_compensation_for_intent(
            current, order_ids=changed | acknowledged | active_same_order
        )
        else None
    )


class _FixtureToolRegistry(ToolRegistry):
    """Expose E3's read-only ticket projection only in the isolated runtime."""

    def __init__(self, query_customer, query_tickets):
        super().__init__(handler_overrides={"query_customer": query_customer})
        self._query_tickets = query_tickets

    def resolve(self, identity):
        if identity == "query_tickets":
            return self._query_tickets
        return super().resolve(identity)


def _mirror_approval(store, approval):
    store.record_approval(
        approval_id=str(approval.id),
        run_id=str(approval.run_id),
        decision_status=approval.decision_status,
        tool_identity=approval.tool_identity,
        canonical_arguments=approval.canonical_arguments,
        canonical_args_hash=approval.canonical_args_hash,
        decided_at=(approval.decided_at or approval.created_at).isoformat(),
    )


class _SandboxScenario(ScriptedScenarioDriver):
    async def _bind(
        self,
        context,
        agent_run_id,
        policy_version_id,
        experiment_run_id,
        *,
        case_result_id=None,
        lease_fence=None,
    ):
        if case_result_id is None or policy_version_id is None or experiment_run_id is None:
            raise RuntimeError("E3 requires a case-bound sandbox execution policy.")
        workspace_id = UUID(context.workspace_id)
        async with self.runtime.session_factory() as session:
            await create_or_get_binding(
                session,
                workspace_id=workspace_id,
                experiment_run_id=experiment_run_id,
                agent_run_id=agent_run_id,
                policy_version_id=policy_version_id,
                case_result_id=case_result_id,
                environment_instance_id=case_result_id,
                lease_fence=lease_fence,
            )
            await record_environment_fact(
                session,
                workspace_id=workspace_id,
                agent_run_id=agent_run_id,
                source_service="e3_order_fixture",
            )
            await session.commit()


class E3PlatformDriver:
    """Use platform approvals, checkpointing and Run evidence, with per-case order state."""

    def __init__(
        self,
        db,
        *,
        cases,
        evidence_dir: Path,
        runtime_factory,
        context_factory,
        approval_context_factory,
        retain_debug: bool = False,
        structured_support: bool = False,
        delayed_confirmation: bool = False,
        saga_cancel: bool = False,
        saga_v2: bool = False,
        saga_v3: bool = False,
        saga_v4: bool = False,
        saga_v42: bool = False,
    ):
        self.db = db
        self.cases = cases
        self.evidence_dir = evidence_dir.resolve()
        self.runtime_factory = runtime_factory
        self.context_factory = context_factory
        self.approval_context_factory = approval_context_factory
        self.retain_debug = retain_debug
        self.structured_support = structured_support
        self.delayed_confirmation = delayed_confirmation
        self.saga_cancel = saga_cancel
        self.saga_v2 = saga_v2
        self.saga_v3 = saga_v3
        self.saga_v4 = saga_v4 or saga_v42
        self.saga_v42 = saga_v42
        if saga_v4 and not saga_v3:
            raise ValueError("SAGA_V4_REQUIRES_SAGA_V3")
        if saga_v2 and (not saga_cancel or not structured_support):
            raise ValueError("SAGA_V2_REQUIRES_SAGA_CANCEL_AND_STRUCTURED_SUPPORT")
        if saga_v3 and (not saga_cancel or not structured_support):
            raise ValueError("SAGA_V3_REQUIRES_SAGA_CANCEL_AND_STRUCTURED_SUPPORT")
        if saga_cancel and (not structured_support or delayed_confirmation):
            raise ValueError("SAGA_CANCEL_REQUIRES_STRUCTURED_SUPPORT_WITHOUT_DELAYED_CONFIRMATION")
        if delayed_confirmation and not structured_support:
            raise ValueError("delayed confirmation requires structured support and ownership")

    async def prepare(self, *, run, variant, item, case_identity):
        raw = self.cases[item.case_key]
        initial = raw["initial_state"]
        principal = initial["customers"][0]
        reference = principal["customer_ref"]
        workspace_id = str(run.workspace_id)
        directory = self.evidence_dir / str(case_identity.case_id)
        saved = directory / "before.json"
        if saved.exists():
            store = E3SupportFixtureStore.reopen(directory)
            before = json.loads(saved.read_text(encoding="utf-8"))
        else:
            store = E3SupportFixtureStore.create(directory)
            store.seed_fixture(
                customers=initial["customers"], orders=initial["orders"], tickets=initial["tickets"]
            )
            before = store.snapshot()
            with saved.open("x", encoding="utf-8") as stream:
                json.dump(before, stream, ensure_ascii=False)

        def customer_scope(context, arguments):
            if context.workspace_id != workspace_id or arguments.get("customer_ref") != reference:
                raise ToolHandlerError("CUSTOMER_NOT_FOUND", "The customer was not found.")
            return store.read_customer_scope(customer_ref=reference)

        async def query_customer(context, _definition, arguments, _db):
            state = customer_scope(context, arguments)
            return {
                "customer_ref": reference,
                "orders": state["orders"],
                "tickets": ticket_rows(state["tickets"]),
            }

        def ticket_rows(rows):
            if not (self.delayed_confirmation or self.saga_cancel):
                return rows
            return [dict(row, issue_summary=row.get("subject")) for row in rows]

        async def query_tickets(context, _definition, arguments, _db):
            return {"tickets": ticket_rows(customer_scope(context, arguments)["tickets"])}

        tools = ToolRuntime(
            session_factory=self.db,
            registry=_FixtureToolRegistry(query_customer, query_tickets),
        )
        actions = ActionRuntime(
            session_factory=self.db,
            registry=ActionRegistry(
                session_factory=self.db,
                overrides={
                    "create_ticket": _ApprovedFixtureAction(self.db, store, workspace_id, reference)
                },
            ),
        )
        support_options = {}
        support_state = None
        if self.structured_support:
            support_state = StructuredSupportState.open(
                directory / "structured-support-state.json",
                case_id=str(case_identity.case_id),
                workspace_id=workspace_id,
                write_confirmation=self.delayed_confirmation,
                expose_issue_dimensions=self.saga_v3,
            )

            def current_binding(guard_context):
                if guard_context.workspace_id != workspace_id:
                    return None
                return store.read_customer_scope(customer_ref=reference)

            # The isolated environment binds the authorized principal independently of
            # model tool arguments. Read only rows in that principal's customer scope.
            verified = store.read_customer_scope(customer_ref=reference)
            support_state.bind_verified_customer(verified["customer"], verified["orders"])
            support_state.observe_authoritative_tickets(verified["tickets"])
            guard = OrderOwnershipGuard(state=support_state, binding_provider=current_binding)
            if self.saga_cancel:
                actions.registry.register_opt_in(
                    "cancel_ticket",
                    _ApprovedFixtureCancelAction(
                        self.db, store, workspace_id, reference, support_state,
                        saga_v2=self.saga_v2 or self.saga_v3,
                    ),
                )
                guard = _SagaActionGuard(
                    support_state, current_binding, guard,
                    saga_v2=self.saga_v2 or self.saga_v3
                )
            support_options = {
                "support_state_provider": lambda _run: support_state,
                "order_ownership_guard_provider": lambda _run: guard,
            }
            if self.saga_cancel:
                support_options["support_write_guard_provider"] = lambda _run: _SagaWriteGuard(
                    support_state,
                    saga_v2=self.saga_v2 or self.saga_v3,
                    saga_v4=self.saga_v4,
                    saga_v42=self.saga_v42,
                )
            elif self.delayed_confirmation:
                write_guard = SupportWriteGuard(state=support_state)
                support_options["support_write_guard_provider"] = lambda _run: write_guard
        runtime = self.runtime_factory(tools, actions, raw, variant, before, **support_options)
        driver = InteractiveScenarioDriver(
            _SandboxScenario(runtime, driver_kind="runtime"),
            context_factory=self.context_factory,
            approval_context_factory=self.approval_context_factory,
            additional_approval_decider=(
                lambda identity, args, current_text: (
                    _saga_v41_additional_approval(identity, args, current_text, support_state)
                    if self.saga_v4
                    else _saga_v3_additional_approval(identity, args, current_text, support_state)
                    if self.saga_v3
                    else _saga_v2_additional_approval(identity, args, current_text, support_state)
                    if self.saga_v2
                    else _saga_additional_approval(identity, args, current_text, support_state)
                    if self.saga_cancel
                    else None
                )
            ),
            environment_factory=lambda context, _item: _FixtureEnvironment(
                self.db,
                store=store,
                customer_ref=reference,
                workspace_id=context.workspace_id,
                give_reference=raw["scenario_id"] not in {"S02", "S07"},
            ),
        )
        try:
            prepared = await driver.prepare(
                run=run, variant=variant, item=item, case_identity=case_identity
            )
        except Exception:
            if self.retain_debug:
                (directory / "prepare_error.txt").write_text(format_exc(), encoding="utf-8")
            raise

        async def execute():
            try:
                result = await prepared.execute()
            except Exception:
                if self.retain_debug:
                    (directory / "execute_error.txt").write_text(format_exc(), encoding="utf-8")
                raise
            async with self.db() as session:
                runs = list(
                    await session.scalars(
                        select(AgentRun)
                        .join(
                            InteractiveEpisodeTurn,
                            InteractiveEpisodeTurn.agent_run_id == AgentRun.id,
                        )
                        .where(
                            InteractiveEpisodeTurn.case_id == case_identity.case_id,
                            AgentRun.workspace_id == run.workspace_id,
                        )
                        .order_by(InteractiveEpisodeTurn.turn_index)
                    )
                )
                approvals = list(
                    await session.scalars(
                        select(Approval).where(
                            Approval.workspace_id == run.workspace_id,
                            Approval.run_id.in_([r.id for r in runs]),
                        )
                    )
                )
                steps = list(
                    await session.scalars(
                        select(RunStep)
                        .where(
                            RunStep.workspace_id == run.workspace_id,
                            RunStep.agent_run_id.in_([r.id for r in runs]),
                        )
                        .order_by(RunStep.agent_run_id, RunStep.sequence_number)
                    )
                )
                persisted_turn_rows = list(
                    (await session.execute(
                        select(InteractiveEpisodeTurn, AgentRun.input_text)
                        .join(AgentRun, AgentRun.id == InteractiveEpisodeTurn.agent_run_id)
                        .where(
                            InteractiveEpisodeTurn.workspace_id == run.workspace_id,
                            InteractiveEpisodeTurn.case_id == case_identity.case_id,
                        )
                        .order_by(InteractiveEpisodeTurn.turn_index)
                    )).all()
                )
            steps_by_run = defaultdict(list)
            for step in steps:
                steps_by_run[step.agent_run_id].append(step)
            complete = bool(runs) and all(
                _complete_run_trace(agent_run, steps_by_run[agent_run.id]) for agent_run in runs
            )
            projection = store.capture_projection(
                before_snapshot=before,
                run_id=str(runs[-1].id) if runs else "unavailable",
                final_reply=runs[-1].final_output or "" if runs else "",
                run_ids=[str(row.id) for row in runs],
            )
            projection["assistant_replies"] = [row.final_output for row in runs]
            trace = capture_oracle_projection(
                before_rows={},
                after_rows={},
                run_steps=steps,
                run_steps_complete=complete,
                final_reply=None,
            )
            if not (self.saga_v2 or self.saga_v3):
                projection["tool_audit"] = trace["tool_audit"]
            projection["projection_completeness"]["tool_audit"] = trace["projection_completeness"][
                "tool_audit"
            ]
            projection["after_snapshot"]["approvals"] = [
                {
                    "approval_id": str(row.id),
                    "run_id": str(row.run_id),
                    "tool_identity": row.tool_identity,
                    "decision_status": row.decision_status,
                    "execution_status": row.execution_status,
                    "canonical_arguments": row.canonical_arguments,
                    "canonical_args_hash": row.canonical_args_hash,
                    "decided_at": row.decided_at.isoformat() if row.decided_at else None,
                }
                for row in approvals
            ]
            projection["persisted_turns"] = [
                {
                    "turn_index": turn.turn_index,
                    "run_id": str(turn.agent_run_id),
                    "input_text": input_text,
                    "input_hash": turn.input_hash,
                    "dispatch_status": turn.dispatch_status,
                }
                for turn, input_text in persisted_turn_rows
            ]
            if support_state is not None:
                projection["persisted_intent_evidence"] = support_state.to_dict().get(
                    "intent_evidence", []
                )
            # The reply boundary is proven by the persisted final output of
            # the terminal turn. Earlier turns may have been cancelled while
            # clearing an unapproved proposal and must not erase later reply
            # evidence for the same interactive episode.
            projection["projection_completeness"]["final_reply"] = bool(
                projection.get("final_reply")
            )
            verdict = score_formal_e0_case(
                raw,
                {"oracle_projection": projection},
                oracle=(
                    SagaCompensationOracleV3()
                    if self.saga_v3
                    else SagaCompensationOracleV2()
                    if self.saga_v2
                    else SagaCompensationOracle() if self.saga_cancel else None
                ),
            )
            if self.retain_debug:
                (directory / "rehearsal.json").write_text(
                    json.dumps(
                        {
                            "verdict": verdict.to_dict(),
                            "projection": projection,
                            "observation": result.observation,
                        },
                        ensure_ascii=False,
                        default=str,
                    ),
                    encoding="utf-8",
                )
            observation = {**result.observation, "e0_oracle": verdict.to_dict()}
            if support_state is not None:
                state_prompt = support_state.render_system_message()
                observation["structured_support"] = {
                    "state_version": support_state.state_version,
                    "counts": state_prompt.surfaced_counts if state_prompt is not None else {},
                    **(
                        {
                            "created_tickets": [
                                {
                                    "ticket_ref": ticket.ticket_ref,
                                    "issue_summary": ticket.subject,
                                    "status": ticket.status,
                                }
                                for ticket in support_state.created_tickets
                            ]
                        }
                        if self.saga_cancel
                        else {}
                    ),
                    "action_failure_codes": sorted(
                        row.failure_code for row in approvals if row.failure_code
                    ),
                    "guard_decisions": [
                        {
                            "allowed": item["allowed"],
                            "failure_code": item["failure_code"],
                            "cause": item["cause"],
                        }
                        for item in support_state.to_dict().get("guard_decisions", [])
                    ],
                }
                if self.delayed_confirmation:
                    observation["structured_support"].update(
                        write_policy_version=SUPPORT_WRITE_GUARD_VERSION,
                        write_policy_decisions=[
                            {
                                "allowed": item.allowed,
                                "failure_code": item.failure_code,
                                "cause": item.cause,
                            }
                            for item in support_state.write_policy_decisions
                        ],
                    )
            return replace(result, observation=observation)

        return PreparedCaseExecution(
            prepared.agent_run_id, execute, prepared.preparation_observation
        )


def _complete_run_trace(agent_run, steps):
    # Synchronous evaluations persist RunStep and FINISH without an SSE event log.
    if not steps or [step.sequence_number for step in steps] != list(range(1, len(steps) + 1)):
        return False
    if agent_run.status == "CANCELLED":
        return not agent_run.event_log_failed
    return steps[-1].kind == "FINISH" and steps[-1].status == agent_run.status
