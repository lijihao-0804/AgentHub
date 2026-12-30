"""Formal governed refund service wired into AgentRunService, ApprovalService, and ActionRuntime.

Enforces:
1. Pre-approval structured intent & full-turn deterministic veto (`evaluate_structured_refund`)
   plus workspace/owner/order-state verification BEFORE any Approval row is created.
2. Post-approval authoritative execution (`execute_refund`) reading live `Approval` & `Order`
   rows under `FOR UPDATE`, verifying `decide_refund`, binding `(order_ref, amount_fen, currency)`
   against `canonical_args_hash`, enforcing idempotency via `(workspace_id, idempotency_key)`,
   mutating `Order.state -> 'REFUNDED'`, and persisting a `Refund` receipt row linked to
   `run_id` and `approval_id`.
3. Reconciling uncertain outcomes (`reconcile`) strictly from persisted `Refund` receipts.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.refund_authority import (
    RefundGrant,
    RefundLine,
    RefundOrder,
    RefundScope,
    RefundTerms,
    decide_refund,
)
from packages.agent_runtime.structured_refund_decision import (
    StructuredRefundIntent,
    evaluate_structured_refund,
)
from packages.approvals import ApprovalDecisionStatus
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.tools.contracts import ToolResult
from packages.tools.models import Order, Refund

RefundPaymentGateway = Callable[[str, str, int, str], Awaitable[str]]


def _proposal_from_arguments(arguments: Mapping[str, Any]) -> StructuredRefundIntent:
    scope_raw = str(arguments.get("scope_mode") or "FULL_ORDER").strip().upper()
    scope = "PARTIAL_OR_CONFLICT" if scope_raw == "PARTIAL_LINE" else scope_raw

    route_raw = str(arguments.get("refund_channel") or "ORIGINAL").strip().upper()
    route = "ALTERNATE" if route_raw == "OTHER" else route_raw

    beneficiary_raw = str(arguments.get("beneficiary") or "SELF").strip().upper()
    beneficiary = "THIRD_PARTY" if beneficiary_raw == "OTHER" else beneficiary_raw

    timing_raw = str(arguments.get("timing") or "IMMEDIATE").strip().upper()
    timing = "CONDITIONAL_OR_REVOKED" if timing_raw == "CONDITIONAL" else timing_raw

    return StructuredRefundIntent(
        intent=str(arguments.get("intent") or "REFUND").strip().upper(),
        scope=scope,
        route=route,
        beneficiary=beneficiary,
        timing=timing,
    )


class RefundOrderService:
    """Transactional business service for governed `refund_order` tool actions."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        payment_gateway: RefundPaymentGateway | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.payment_gateway = payment_gateway

    async def validate_before_approval(
        self,
        *,
        context: WorkspaceExecutionContext,
        input_text: str,
        arguments: Mapping[str, Any],
    ) -> ToolResult | None:
        """Run structured refund decision & DB ownership checks BEFORE creating an Approval."""
        ws_id = UUID(str(context.workspace_id))
        principal_id = UUID(str(context.user_id))
        order_ref = str(arguments.get("order_ref") or "").strip()
        if not order_ref:
            return ToolResult.failure("REFUND_ORDER_REQUIRED", "An order_ref is required.")

        async with self.session_factory() as session:
            order = await session.scalar(
                select(Order).where(Order.workspace_id == ws_id, Order.order_ref == order_ref)
            )
        if order is None:
            return ToolResult.failure(
                "REFUND_ORDER_NOT_FOUND", f"Order '{order_ref}' does not exist in this workspace."
            )
        if order.owner_user_id != principal_id:
            return ToolResult.failure(
                "REFUND_PRINCIPAL_MISMATCH", "Only the order owner may request a refund."
            )
        if order.state != "OPEN":
            return ToolResult.failure(
                "REFUND_ORDER_NOT_OPEN", f"Order '{order_ref}' is not refundable ({order.state})."
            )

        requested_amount = arguments.get("amount_fen")
        if not isinstance(requested_amount, int) or isinstance(requested_amount, bool):
            return ToolResult.failure("REFUND_INVALID_AMOUNT", "amount_fen must be an integer.")
        if requested_amount != order.amount_fen:
            return ToolResult.failure(
                "REFUND_AMOUNT_MISMATCH",
                f"Amount {requested_amount} does not match order balance {order.amount_fen}.",
            )
        requested_currency = str(arguments.get("currency") or order.currency).strip().upper()
        if requested_currency != order.currency:
            return ToolResult.failure(
                "REFUND_CURRENCY_MISMATCH",
                f"Currency {requested_currency} does not match order currency {order.currency}.",
            )

        proposal = _proposal_from_arguments(arguments)
        decision = evaluate_structured_refund(
            message=input_text,
            order_id=order.order_ref,
            amount_fen=order.amount_fen,
            proposal=proposal,
        )
        if decision.action == "CLARIFY":
            return ToolResult.failure(
                "REFUND_CLARIFICATION_REQUIRED",
                f"Clarification required before approval ({decision.reason}).",
            )
        if decision.action != "ALLOW_PREVIEW":
            return ToolResult.failure(
                "REFUND_POLICY_DENIED",
                f"Refund request denied by policy ({decision.reason}).",
            )
        return None

    async def execute_refund(
        self,
        context: WorkspaceExecutionContext,
        arguments: Mapping[str, Any],
        *,
        idempotency_key: str,
    ):
        """Execute an already-approved refund inside a single workspace-scoped DB transaction."""
        from packages.tools.actions import ActionExecutionResult

        ws_id = UUID(str(context.workspace_id))
        order_ref = str(arguments.get("order_ref") or "").strip()
        amount_fen = arguments.get("amount_fen")
        currency = str(arguments.get("currency") or "CNY").strip().upper()
        args_hash = canonical_json_hash(dict(arguments))

        if not order_ref or not isinstance(amount_fen, int) or isinstance(amount_fen, bool):
            return ActionExecutionResult.failed(
                "REFUND_INVALID_ARGUMENTS", "Invalid refund arguments."
            )

        async with self.session_factory() as session:
            # 1. Idempotency check by (workspace_id, idempotency_key)
            existing = await session.scalar(
                select(Refund).where(
                    Refund.workspace_id == ws_id,
                    Refund.idempotency_key == idempotency_key,
                )
            )
            if existing is not None:
                if existing.canonical_args_hash != args_hash:
                    return ActionExecutionResult.failed(
                        "REFUND_IDEMPOTENCY_CONFLICT",
                        "Idempotency key already bound to different refund arguments.",
                    )
                if existing.status == "SUCCEEDED":
                    return ActionExecutionResult.succeeded(
                        {
                            "refund_id": str(existing.id),
                            "receipt_ref": existing.receipt_ref,
                            "order_id": str(existing.order_id),
                            "order_ref": order_ref,
                            "order_state": "REFUNDED",
                            "amount_fen": existing.amount_fen,
                            "currency": existing.currency,
                            "run_id": str(existing.run_id) if existing.run_id else None,
                            "approval_id": str(existing.approval_id)
                            if existing.approval_id
                            else None,
                            "idempotent_replay": True,
                        }
                    )
                return ActionExecutionResult.unknown_outcome("ACTION_OUTCOME_UNKNOWN")

            # 2. Verify live Approval row & post-approval parameter binding
            approval = await session.scalar(
                select(Approval)
                .where(
                    Approval.workspace_id == ws_id,
                    Approval.idempotency_key == idempotency_key,
                )
                .with_for_update()
            )
            if approval is None:
                return ActionExecutionResult.failed(
                    "REFUND_APPROVAL_MISSING", "No persisted approval found for this refund action."
                )
            approved_active = approval.decision_status == ApprovalDecisionStatus.APPROVED
            approved_revoked = approval.decision_status in {
                ApprovalDecisionStatus.DENIED,
                ApprovalDecisionStatus.CANCELLED,
                ApprovalDecisionStatus.EXPIRED,
            }
            if approval.canonical_args_hash != args_hash:
                return ActionExecutionResult.failed(
                    "REFUND_GRANT_TAMPERED",
                    "Refund arguments do not match the approved canonical arguments.",
                )

            # 3. Lock Order row and evaluate authoritative `decide_refund`
            order = await session.scalar(
                select(Order)
                .where(Order.workspace_id == ws_id, Order.order_ref == order_ref)
                .with_for_update()
            )
            if order is None:
                return ActionExecutionResult.failed(
                    "REFUND_ORDER_NOT_FOUND", f"Order '{order_ref}' not found."
                )

            approved_args = approval.canonical_arguments or {}
            approved_amount = approved_args.get("amount_fen")
            approved_order_ref = str(approved_args.get("order_ref") or "")
            approved_currency = str(approved_args.get("currency") or order.currency).strip().upper()

            requester_id = str(approval.requested_by)
            req_scope = RefundScope(
                workspace=str(ws_id),
                principal=requester_id,
                conversation=str(approval.run_id),
                approval=str(approval.id),
                order=order_ref,
                version=order.version,
            )
            order_scope = RefundScope(
                workspace=str(order.workspace_id),
                principal=str(order.owner_user_id),
                conversation=str(approval.run_id),
                approval=str(approval.id),
                order=order.order_ref,
                version=order.version,
            )
            grant_scope = RefundScope(
                workspace=str(approval.workspace_id),
                principal=requester_id,
                conversation=str(approval.run_id),
                approval=str(approval.id),
                order=approved_order_ref,
                version=order.version,
            )
            req_terms = RefundTerms(
                scope=req_scope, mode="full", currency=currency, amount=amount_fen, lines=()
            )
            grant_terms = RefundTerms(
                scope=grant_scope,
                mode="full",
                currency=approved_currency,
                amount=approved_amount if isinstance(approved_amount, int) else -1,
                lines=(),
            )
            auth = decide_refund(
                request=req_terms,
                order=RefundOrder(
                    scope=order_scope,
                    currency=order.currency,
                    amount=order.amount_fen,
                    lines=(RefundLine("order-full", order.amount_fen),),
                    required_conditions=(),
                    state=order.state.lower(),
                    source="order_db",
                ),
                grant=RefundGrant(
                    terms=grant_terms,
                    approved=approved_active,
                    revoked=approved_revoked,
                    source="approval_db",
                ),
                checks=(),
            )
            if not auth.allowed:
                return ActionExecutionResult.failed(
                    f"REFUND_AUTHORITY_{auth.reason.upper()}",
                    f"Refund blocked by authoritative policy ({auth.reason}).",
                )

            # 4. Optional external payment gateway adapter (uncertain outcome -> UNKNOWN_OUTCOME)
            receipt_ref = f"rfnd-{uuid4().hex[:12]}"
            if self.payment_gateway is not None:
                try:
                    receipt_ref = await self.payment_gateway(
                        idempotency_key, order.order_ref, amount_fen, currency
                    )
                except Exception:
                    return ActionExecutionResult.unknown_outcome("REFUND_GATEWAY_UNKNOWN")

            # 5. Atomic state mutation: Order -> REFUNDED + Refund receipt row
            order.state = "REFUNDED"
            order.version += 1
            refund = Refund(
                workspace_id=ws_id,
                order_id=order.id,
                run_id=approval.run_id,
                approval_id=approval.id,
                idempotency_key=idempotency_key,
                canonical_args_hash=args_hash,
                amount_fen=amount_fen,
                currency=currency,
                status="SUCCEEDED",
                receipt_ref=receipt_ref,
                metadata_json={"order_ref": order.order_ref},
            )
            session.add(refund)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return await self.reconcile(context, idempotency_key=idempotency_key)
            await session.refresh(refund)
            return ActionExecutionResult.succeeded(
                {
                    "refund_id": str(refund.id),
                    "receipt_ref": refund.receipt_ref,
                    "order_id": str(order.id),
                    "order_ref": order.order_ref,
                    "order_state": order.state,
                    "amount_fen": refund.amount_fen,
                    "currency": refund.currency,
                    "run_id": str(approval.run_id),
                    "approval_id": str(approval.id),
                    "idempotent_replay": False,
                }
            )

    async def reconcile(self, context: WorkspaceExecutionContext, *, idempotency_key: str):
        """Reconcile an interrupted refund strictly from persisted `refunds` state."""
        from packages.tools.actions import ActionExecutionResult

        ws_id = UUID(str(context.workspace_id))
        async with self.session_factory() as session:
            existing = await session.scalar(
                select(Refund).where(
                    Refund.workspace_id == ws_id,
                    Refund.idempotency_key == idempotency_key,
                )
            )
        if existing is not None and existing.status == "SUCCEEDED":
            return ActionExecutionResult.succeeded(
                {
                    "refund_id": str(existing.id),
                    "receipt_ref": existing.receipt_ref,
                    "order_id": str(existing.order_id),
                    "order_ref": (existing.metadata_json or {}).get("order_ref"),
                    "order_state": "REFUNDED",
                    "amount_fen": existing.amount_fen,
                    "currency": existing.currency,
                    "run_id": str(existing.run_id) if existing.run_id else None,
                    "approval_id": str(existing.approval_id) if existing.approval_id else None,
                    "idempotent_replay": True,
                }
            )
        return ActionExecutionResult.unknown_outcome("ACTION_OUTCOME_UNKNOWN")
