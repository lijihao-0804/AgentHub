"""Opt-in, approval-bound cancellation for tickets created by this runtime."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.models import AgentRun, ToolRevision
from packages.approvals.contracts import (
    ApprovalDecisionStatus,
    ApprovalExecutionStatus,
    canonicalize_arguments,
)
from packages.approvals.models import Approval
from packages.approvals.service import complete_local_write
from packages.core.canonical.json_hash import canonical_json_hash
from packages.tools.models import Customer, Ticket


@dataclass(frozen=True, slots=True)
class VerifiedCancelledIntent:
    """Server-authored intent permit; never constructed from model/tool arguments."""

    workspace_id: str
    organization_id: str
    run_id: str
    case_id: str | None
    thread_id: str
    customer_id: UUID
    ticket_ref: str
    server_authored: bool


@dataclass(frozen=True, slots=True)
class VerifiedReplacementAuthorization:
    workspace_id: str
    organization_id: str
    run_id: str
    case_id: str | None
    thread_id: str
    customer_id: UUID
    customer_ref: str
    subject: str
    server_authored: bool


@dataclass(frozen=True, slots=True)
class CancellationCallPermit:
    intent: VerifiedCancelledIntent
    run_id: str
    case_id: str | None
    arguments_hash: str


_active_cancellation_permit: ContextVar[CancellationCallPermit | None] = ContextVar(
    "agenthub_active_cancellation_permit", default=None
)


def set_cancellation_permit(permit: CancellationCallPermit) -> Token:
    return _active_cancellation_permit.set(permit)


def reset_cancellation_permit(token: Token) -> None:
    _active_cancellation_permit.reset(token)


def active_cancellation_permit() -> CancellationCallPermit | None:
    return _active_cancellation_permit.get()


CancelledIntentProvider = Callable[
    [Any, AgentRun, Any], VerifiedCancelledIntent | VerifiedReplacementAuthorization | None
    | Awaitable[VerifiedCancelledIntent | VerifiedReplacementAuthorization | None]
]


async def resolve_intent(provider: CancelledIntentProvider, *, context: Any, run: AgentRun,
                         thread: Any, case_id: UUID | None) -> VerifiedCancelledIntent | None:
    value = provider(context, run, thread)
    if inspect.isawaitable(value):
        value = await value
    if value is None:
        return None
    if not isinstance(value, VerifiedCancelledIntent):
        raise ValueError("CANCEL_INTENT_PROVIDER_INVALID")
    verify_intent(value, context, run, thread, case_id)
    return value


async def resolve_create_authorization(
    provider: CancelledIntentProvider,
    *,
    context: Any,
    run: AgentRun,
    thread: Any,
    case_id: UUID | None,
    arguments: Mapping[str, Any],
):
    value = provider(context, run, thread)
    if inspect.isawaitable(value):
        value = await value
    if value is None:
        return None
    expected = (
        str(context.workspace_id),
        str(context.organization.organization_id),
        str(run.id),
        str(case_id) if case_id is not None else None,
        str(run.thread_id) if run.thread_id is not None else None,
    )
    actual = (
        value.workspace_id, value.organization_id, value.run_id, value.case_id, value.thread_id
    )
    if not getattr(value, "server_authored", False) or actual != expected or thread is None:
        raise ValueError("CANCEL_INTENT_SCOPE_INVALID")
    if isinstance(value, VerifiedCancelledIntent):
        return value
    if not isinstance(value, VerifiedReplacementAuthorization):
        raise ValueError("CANCEL_INTENT_PROVIDER_INVALID")
    if (
        arguments.get("customer_ref") != value.customer_ref
        or str(arguments.get("subject", "")).strip().casefold()
        != value.subject.strip().casefold()
    ):
        raise ValueError("CANCEL_REPLACEMENT_AUTHORIZATION_MISMATCH")
    return value


def verify_intent(
    intent: VerifiedCancelledIntent,
    context: Any,
    run: AgentRun,
    thread: Any,
    case_id: UUID | None,
) -> None:
    expected = (
        str(context.workspace_id),
        str(context.organization.organization_id),
        str(run.id),
        str(case_id) if case_id is not None else None,
        str(run.thread_id) if run.thread_id is not None else None,
    )
    actual = (
        intent.workspace_id, intent.organization_id, intent.run_id,
        intent.case_id, intent.thread_id,
    )
    if (
        not intent.server_authored
        or thread is None
        or str(thread.id) != actual[4]
        or actual != expected
    ):
        raise ValueError("CANCEL_INTENT_SCOPE_INVALID")


class TicketCancellationService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def cancel(
        self,
        *,
        context: Any,
        run: AgentRun,
        current_approval_id: UUID,
        intent: VerifiedCancelledIntent,
        arguments: Mapping[str, Any],
        idempotency_key: str,
        definition: Any,
    ) -> dict[str, Any]:
        workspace_id = UUID(context.workspace_id)
        ticket_ref = arguments.get("ticket_ref")
        if ticket_ref != intent.ticket_ref:
            raise ValueError("CANCEL_INTENT_TARGET_MISMATCH")
        args_hash = canonical_json_hash(dict(arguments))
        reason = arguments.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("CANCEL_REASON_REQUIRED")
        async with self.session_factory() as session:
            async with session.begin():
                # The execution context is the Run actor, not necessarily the
                # approver. Enforce actor ownership even on receipt-only replay.
                if not context.user_id:
                    raise ValueError("CANCEL_APPROVAL_SCOPE_INVALID")
                actor_id = UUID(context.user_id)
                # Same lock order as complete_execution and lease recovery.
                current_run = await session.scalar(
                    select(AgentRun).where(
                        AgentRun.workspace_id == workspace_id,
                        AgentRun.created_by == actor_id,
                        AgentRun.id == run.id,
                    ).with_for_update()
                )
                # A missing actor-scoped Run is not evidence of a thread mismatch.
                if current_run is None:
                    raise ValueError("CANCEL_APPROVAL_SCOPE_INVALID")
                if (
                    current_run.thread_id != run.thread_id
                    or str(current_run.thread_id) != intent.thread_id
                    or str(current_run.id) != intent.run_id
                    or str(workspace_id) != intent.workspace_id
                ):
                    raise ValueError("CANCEL_APPROVAL_THREAD_INVALID")
                current = await session.scalar(select(Approval).where(
                    Approval.workspace_id == workspace_id,
                    Approval.requested_by == actor_id,
                    Approval.id == current_approval_id,
                    Approval.run_id == run.id,
                    Approval.idempotency_key == idempotency_key,
                    Approval.tool_identity == "cancel_ticket",
                    Approval.decision_status == ApprovalDecisionStatus.APPROVED,
                    Approval.execution_status.in_(
                        (ApprovalExecutionStatus.CLAIMED, ApprovalExecutionStatus.SUCCEEDED)
                    ),
                ).with_for_update())
                if current is None:
                    raise ValueError("CANCEL_APPROVAL_SCOPE_INVALID")
                if (
                    definition.identity != "cancel_ticket"
                    or definition.effect.value != "WRITE"
                    or definition.source_kind.value != "BUILTIN"
                ):
                    raise ValueError("CANCEL_APPROVAL_NOT_WRITE")
                if (
                    current.canonical_arguments != dict(arguments)
                    or current.canonical_args_hash != args_hash
                ):
                    raise ValueError("CANCEL_APPROVAL_ARGUMENTS_MISMATCH")
                if current.tool_revision_id is not None:
                    current_revision = await session.scalar(select(ToolRevision).where(
                        ToolRevision.workspace_id == workspace_id,
                        ToolRevision.id == current.tool_revision_id,
                    ))
                    spec = current_revision.spec if current_revision is not None else None
                    if (
                        not isinstance(spec, Mapping)
                        or spec.get("identity") != definition.identity
                        or str(spec.get("effect", "")).upper() != "WRITE"
                        or current_revision.spec_hash != definition.spec_hash
                        or canonical_json_hash(spec) != current_revision.spec_hash
                        or definition.revision_id != current.tool_revision_id
                    ):
                        raise ValueError("CANCEL_APPROVAL_NOT_WRITE")
                else:
                    schema = definition.input_schema
                    if (
                        not isinstance(schema, Mapping)
                        or not {"ticket_ref", "reason"}.issubset(
                            set(schema.get("required", ()))
                        )
                    ):
                        raise ValueError("CANCEL_FROZEN_BUILTIN_SPEC_INVALID")
                    canonicalize_arguments(arguments, schema)
                ticket = await session.scalar(select(Ticket).join(
                    Customer, (Customer.workspace_id == Ticket.workspace_id) &
                    (Customer.id == Ticket.customer_id)).where(
                        Ticket.workspace_id == workspace_id,
                        Ticket.ticket_ref == ticket_ref,
                        Ticket.customer_id == intent.customer_id,
                        Customer.id == intent.customer_id,
                    ).with_for_update(of=Ticket))
                if ticket is None:
                    raise ValueError("CANCEL_TICKET_NOT_OWNED")
                receipt = (ticket.metadata_json or {}).get("cancellation")
                # Exact replay succeeds even though the ticket is already closed.
                if isinstance(receipt, dict) and receipt.get("idempotency_key") == idempotency_key:
                    if receipt.get("arguments_hash") != args_hash:
                        raise ValueError("CANCEL_IDEMPOTENCY_CONFLICT")
                    return dict(receipt["result"])
                if current.execution_status != ApprovalExecutionStatus.CLAIMED:
                    raise ValueError("CANCEL_RECEIPT_MISSING")
                original = await session.scalar(select(Approval).join(
                    AgentRun, (AgentRun.workspace_id == Approval.workspace_id) &
                    (AgentRun.id == Approval.run_id)).where(
                        Approval.workspace_id == workspace_id,
                        Approval.idempotency_key == ticket.idempotency_key,
                        Approval.requested_by == actor_id,
                        Approval.tool_identity == "create_ticket",
                        Approval.decision_status == ApprovalDecisionStatus.APPROVED,
                        Approval.execution_status.in_((
                            ApprovalExecutionStatus.SUCCEEDED,
                            ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
                        )),
                        AgentRun.thread_id == current_run.thread_id,
                        AgentRun.created_by == actor_id,
                    ))
                if original is None:
                    raise ValueError("CANCEL_ORIGINAL_CREATE_UNVERIFIED")
                if ticket.status != "OPEN":
                    raise ValueError("CANCEL_TICKET_NOT_OPEN")
                ticket.status = "CANCELLED"
                ticket.version += 1
                result = {"ticket_ref": ticket.ticket_ref, "status": ticket.status,
                          "version": ticket.version}
                metadata = dict(ticket.metadata_json or {})
                metadata["cancellation"] = {"idempotency_key": idempotency_key,
                                             "arguments_hash": args_hash, "result": result}
                ticket.metadata_json = metadata
                # No commit between the local effect and the durable success.
                # A later graph completion can only read this terminal receipt.
                await complete_local_write(
                    session, current_run, current, owner=run.execution_owner, result=result
                )
                return result
