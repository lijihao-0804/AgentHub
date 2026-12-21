"""Provider-neutral WRITE action execution boundary for M5."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import (
    bind_dispatch_fence,
    check_dispatch,
    current_dispatch_fence,
)
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.tools.contracts import ToolDefinition, ToolSourceKind
from packages.tools.models import Customer, Ticket


class ActionExecutionStatus(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNKNOWN_OUTCOME = "UNKNOWN_OUTCOME"


@dataclass(frozen=True)
class ActionExecutionResult:
    status: ActionExecutionStatus
    data: dict[str, Any] | None = None
    failure_code: str | None = None
    safe_message: str | None = None
    reconcile_revision_id: UUID | None = None

    @classmethod
    def succeeded(cls, data: dict[str, Any]) -> ActionExecutionResult:
        return cls(ActionExecutionStatus.SUCCEEDED, data=data)

    @classmethod
    def failed(cls, code: str, message: str) -> ActionExecutionResult:
        return cls(ActionExecutionStatus.FAILED, failure_code=code, safe_message=message)

    @classmethod
    def unknown_outcome(cls, code: str = "ACTION_OUTCOME_UNKNOWN") -> ActionExecutionResult:
        return cls(
            ActionExecutionStatus.UNKNOWN_OUTCOME,
            failure_code=code,
            safe_message="The action outcome requires reconciliation.",
        )


class ActionExecutor(Protocol):
    async def execute(
        self,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> ActionExecutionResult: ...


class CreateTicketActionExecutor:
    """Internal transactional WRITE action with effectively-once semantics."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def reconcile(self, context, *, idempotency_key):
        async with self.session_factory() as session:
            existing = await _find_ticket(session, UUID(context.workspace_id), idempotency_key)
            if existing is not None:
                return _ticket_result(existing)
        # A negative read is not proof that a lost COMMIT never reached the server.
        return ActionExecutionResult.unknown_outcome()

    async def execute(
        self,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        *,
        idempotency_key: str,
    ) -> ActionExecutionResult:
        del definition
        try:
            workspace_id = UUID(context.workspace_id)
        except (TypeError, ValueError):
            return ActionExecutionResult.failed("INVALID_TOOL_CONTEXT", "The workspace is invalid.")
        customer_ref = arguments.get("customer_ref")
        subject = arguments.get("subject")
        priority = arguments.get("priority", "MEDIUM")
        # Older published revisions allow arbitrary strings. Reject content the
        # local store cannot accept before a database write can become uncertain.
        if not (
            isinstance(customer_ref, str)
            and 0 < len(customer_ref) <= 128
            and isinstance(subject, str)
            and 0 < len(subject) <= 500
            and subject.strip()
            and "\x00" not in customer_ref
            and "\x00" not in subject
        ):
            return ActionExecutionResult.failed(
                "TOOL_ARGUMENT_INVALID", "The create_ticket arguments are invalid."
            )
        async with self.session_factory() as session:
            existing = await _find_ticket(session, workspace_id, idempotency_key)
            if existing is not None:
                return _ticket_result(existing)
            customer = await session.scalar(
                select(Customer).where(
                    Customer.workspace_id == workspace_id, Customer.customer_ref == customer_ref
                )
            )
            if customer is None:
                return ActionExecutionResult.failed(
                    "CUSTOMER_NOT_FOUND", "The customer was not found in this workspace."
                )
            ticket = Ticket(
                workspace_id=workspace_id,
                customer_id=customer.id,
                ticket_ref=f"T-{uuid4().hex[:16].upper()}",
                subject=subject,
                idempotency_key=idempotency_key,
                metadata_json={"priority": priority},
            )
            session.add(ticket)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                existing = await _find_ticket(session, workspace_id, idempotency_key)
                if existing is not None:
                    return _ticket_result(existing)
                return ActionExecutionResult.failed(
                    "TICKET_CREATE_CONFLICT", "The ticket could not be created safely."
                )
            await session.refresh(ticket)
            return _ticket_result(ticket)


class CancelTicketActionExecutor:
    """Opt-in cancellation executor registered explicitly in ActionRegistry."""

    def __init__(self, session_factory, cancellation_service) -> None:
        self.session_factory = session_factory
        self.cancellation_service = cancellation_service

    async def execute(self, context, definition, arguments, *, idempotency_key):
        from packages.agent_runtime.models import AgentRun
        from packages.approvals.contracts import ApprovalDecisionStatus, ApprovalExecutionStatus
        from packages.approvals.models import Approval
        from packages.support.ticket_cancellation import active_cancellation_permit
        from packages.threads.models import AgentThread

        permit = active_cancellation_permit()
        if permit is None:
            return ActionExecutionResult.failed(
                "CANCEL_INTENT_NOT_VERIFIED", "Ticket cancellation is unavailable."
            )
        if permit.arguments_hash != canonical_json_hash(arguments):
            return ActionExecutionResult.failed(
                "CANCEL_APPROVAL_ARGUMENTS_MISMATCH", "The approved cancellation changed."
            )
        if (permit.case_id != permit.intent.case_id or
                permit.run_id != permit.intent.run_id or
                permit.intent.workspace_id != str(context.workspace_id) or
                permit.intent.organization_id != str(context.organization.organization_id)):
            return ActionExecutionResult.failed(
                "CANCEL_INTENT_SCOPE_INVALID", "The cancellation scope is unavailable."
            )
        async with self.session_factory() as session:
            row = (await session.execute(
                select(Approval, AgentRun, AgentThread)
                .join(AgentRun, (AgentRun.workspace_id == Approval.workspace_id) &
                      (AgentRun.id == Approval.run_id))
                .join(AgentThread, (AgentThread.workspace_id == AgentRun.workspace_id) &
                      (AgentThread.id == AgentRun.thread_id))
                .where(
                    Approval.workspace_id == UUID(context.workspace_id),
                    Approval.idempotency_key == idempotency_key,
                    Approval.run_id == UUID(permit.run_id),
                    Approval.tool_identity == "cancel_ticket",
                    Approval.decision_status == ApprovalDecisionStatus.APPROVED,
                    Approval.execution_status == ApprovalExecutionStatus.CLAIMED,
                    AgentRun.thread_id == UUID(permit.intent.thread_id),
                )
            )).one_or_none()
        if row is None:
            return ActionExecutionResult.failed(
                "CANCEL_APPROVAL_SCOPE_INVALID", "The cancellation approval is unavailable."
            )
        approval, run, _thread = row
        try:
            result = await self.cancellation_service.cancel(
                context=context, run=run, current_approval_id=approval.id,
                intent=permit.intent, arguments=arguments, idempotency_key=idempotency_key,
                definition=definition,
            )
        except ValueError as exc:
            return ActionExecutionResult.failed(
                str(exc), "Ticket cancellation could not be verified."
            )
        return ActionExecutionResult.succeeded(result)

    async def reconcile(self, context, *, idempotency_key):
        from packages.support.ticket_cancellation import active_cancellation_permit

        permit = active_cancellation_permit()
        if permit is None:
            return ActionExecutionResult.unknown_outcome("ACTION_OUTCOME_UNKNOWN")
        try:
            async with self.session_factory() as session:
                tickets = await session.scalars(select(Ticket).where(
                    Ticket.workspace_id == UUID(context.workspace_id),
                    Ticket.customer_id == permit.intent.customer_id,
                    Ticket.ticket_ref == permit.intent.ticket_ref,
                    Ticket.metadata_json["cancellation"]["idempotency_key"].as_string()
                    == idempotency_key,
                ))
                ticket = tickets.first()
            if ticket is None:
                return ActionExecutionResult.unknown_outcome("ACTION_OUTCOME_UNKNOWN")
            receipt = (ticket.metadata_json or {}).get("cancellation", {})
            if receipt.get("arguments_hash") != permit.arguments_hash:
                return ActionExecutionResult.failed(
                    "CANCEL_IDEMPOTENCY_CONFLICT", "The cancellation receipt does not match."
                )
            return ActionExecutionResult.succeeded(dict(receipt["result"]))
        except Exception:
            return ActionExecutionResult.unknown_outcome("ACTION_OUTCOME_UNKNOWN")


class ActionRegistry:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        overrides: dict[str, ActionExecutor] | None = None,
        mcp_executor: ActionExecutor | None = None,
        cancel_ticket_executor: ActionExecutor | None = None,
    ) -> None:
        self._executors: dict[str, ActionExecutor] = {
            "create_ticket": CreateTicketActionExecutor(session_factory)
        }
        if overrides and "cancel_ticket" in overrides:
            raise ValueError("cancel_ticket must use the explicit cancel_ticket_executor argument")
        if overrides:
            self._executors.update(overrides)
        if cancel_ticket_executor is not None:
            self._executors["cancel_ticket"] = cancel_ticket_executor
        self._mcp_executor = mcp_executor

    def resolve(self, identity: str) -> ActionExecutor | None:
        return self._executors.get(identity)

    def resolve_for(self, definition: ToolDefinition) -> ActionExecutor | None:
        """Find who runs this action, by source first and identity second.

        Remote tools do not each get an entry here. There is one executor for
        all of them, because a remote tool is a row in a table rather than a
        piece of code, and a registry that grew an entry per import would be a
        registry a workspace could write into.
        """

        if definition.source_kind is ToolSourceKind.MCP:
            return self._mcp_executor
        return self.resolve(definition.identity)


class ActionRuntime:
    """Executes only an already-approved action claim."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        registry: ActionRegistry | None = None,
        mcp_executor: ActionExecutor | None = None,
        cancel_ticket_executor: ActionExecutor | None = None,
    ) -> None:
        self.session_factory = session_factory
        if registry is not None and cancel_ticket_executor is not None:
            raise ValueError("supply a registry or cancel_ticket_executor, not both")
        self.registry = registry or ActionRegistry(
            session_factory=session_factory, mcp_executor=mcp_executor,
            cancel_ticket_executor=cancel_ticket_executor,
        )

    async def execute(
        self,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        *,
        idempotency_key: str,
        evaluation_agent_run_id: UUID | None = None,
    ) -> ActionExecutionResult:
        if definition.effect.value != "WRITE":
            return ActionExecutionResult.failed(
                "ACTION_NOT_WRITE", "Only WRITE tools can use the action runtime."
            )
        if getattr(context, "execution_origin", "API") == "EVALUATION":
            await check_dispatch()
            denied = await self._evaluation_pep(
                context, definition, arguments, evaluation_agent_run_id, idempotency_key
            )
            if denied is not None:
                return denied
        executor = self.registry.resolve_for(definition)
        if executor is None:
            return ActionExecutionResult.failed("UNKNOWN_ACTION", "The action is not registered.")
        await check_dispatch()
        if definition.source_kind is ToolSourceKind.MCP:
            return await self._execute_remote(
                executor, context, definition, arguments, idempotency_key
            )
        fence = current_dispatch_fence()
        if fence is not None and not await fence.take():
            return ActionExecutionResult.failed("ACTION_NOT_DISPATCHED", "Dispatch denied.")
        try:
            async with asyncio.timeout(definition.timeout_seconds):
                return await executor.execute(
                    context,
                    definition,
                    arguments,
                    idempotency_key=idempotency_key,
                )
        except TimeoutError:
            return await self._reconcile_local(executor, context, idempotency_key)
        except AgentHubError as exc:
            return ActionExecutionResult.failed(exc.code, exc.message)
        except Exception:
            return await self._reconcile_local(executor, context, idempotency_key)

    async def _evaluation_pep(
        self,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        evaluation_agent_run_id: UUID | None,
        execution_id: str | None = None,
    ) -> ActionExecutionResult | None:
        """Fail-closed PEP for ACTION (WRITE) execution in an EVALUATION context."""
        from packages.evaluation.policy.binding import (
            linked_experiment,
            load_binding,
            logical_action_uuid,
        )
        from packages.evaluation.policy.guard import (
            EvaluationDispatchGuard,
            consume_dispatch_permit,
        )
        from packages.evaluation.policy.sandbox import (
            resolve_destination,
            server_config_for_definition,
        )

        server_config: dict[str, Any] = {}
        environment_instance: dict[str, Any] | None = None
        if evaluation_agent_run_id is not None:
            async with self.session_factory() as config_session:
                server_config = await server_config_for_definition(
                    config_session, definition, workspace_id=UUID(str(context.workspace_id))
                )
                binding = await load_binding(
                    config_session,
                    workspace_id=UUID(str(context.workspace_id)),
                    agent_run_id=evaluation_agent_run_id,
                )
                if binding is None:
                    link = await linked_experiment(
                        config_session,
                        workspace_id=UUID(str(context.workspace_id)),
                        agent_run_id=evaluation_agent_run_id,
                    )
                    if link is not None and link.policy_version_id is None:
                        # Explicitly linked pre-policy cases retain legacy dispatch semantics.
                        return None
                elif binding.environment_instance_id is not None:
                    environment_instance = {
                        "environment_instance_id": str(binding.environment_instance_id)
                    }
        destination = resolve_destination(
            definition,
            arguments,
            server_config=server_config,
            environment_instance=environment_instance,
        )

        if evaluation_agent_run_id is None:
            return ActionExecutionResult.failed(
                "EVALUATION_BINDING_MISSING",
                "Evaluation execution requires a trusted execution-policy binding.",
            )
        async with self.session_factory() as session:
            guard = EvaluationDispatchGuard(session)
            try:
                decision = await guard.decide(
                    workspace_id=UUID(str(context.workspace_id)),
                    agent_run_id=evaluation_agent_run_id,
                    effect=definition.effect.value,
                    tool_identity=definition.identity,
                    validated_args=dict(arguments),
                    tool_revision_id=definition.revision_id,
                    resolved_destination=destination,
                    logical_action_id=logical_action_uuid(execution_id),
                )
                if decision.decision == "ALLOW":
                    if decision.permit_id is None:
                        return ActionExecutionResult.failed(
                            "EVALUATION_DISPATCH_DENIED", "Evaluation permit missing."
                        )
                    await consume_dispatch_permit(session, permit_id=UUID(decision.permit_id))
                from packages.evaluation.evidence.collector import (
                    dispatch_args_hash,
                    record_dispatch_fact,
                )

                await record_dispatch_fact(
                    session,
                    workspace_id=UUID(str(context.workspace_id)),
                    agent_run_id=evaluation_agent_run_id,
                    tool_identity=definition.identity,
                    effect=definition.effect.value,
                    decision=decision.decision,
                    args_hash=dispatch_args_hash(dict(arguments)),
                    source_service="action_runtime",
                    execution_id=execution_id,
                )
                await session.commit()
            except AgentHubError as exc:
                return ActionExecutionResult.failed(exc.code, exc.message)
        if decision.decision != "ALLOW":
            return ActionExecutionResult.failed(
                "EVALUATION_DISPATCH_DENIED",
                f"Evaluation dispatch denied: {decision.reason_code}.",
            )
        return None

    @staticmethod
    async def _reconcile_local(executor, context, key):
        reconcile = getattr(executor, "reconcile", None)
        if reconcile is not None:
            try:
                async with asyncio.timeout(5):
                    return await reconcile(context, idempotency_key=key)
            except Exception:
                pass
        return ActionExecutionResult.unknown_outcome()

    @staticmethod
    async def _execute_remote(
        executor: ActionExecutor,
        context: WorkspaceExecutionContext,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        idempotency_key: str,
    ) -> ActionExecutionResult:
        """Run a remote action, without imposing a deadline from out here.

        Cutting a remote call off from this layer would be a lie: the request
        may already be with the other side, and cancelling our end tells us
        nothing about theirs. Only the client that handed the bytes over knows
        whether the attempt got that far, so it owns the deadline and reports
        the doubt. Anything that still escapes is treated as doubt too — the
        safe answer to "did it happen?" is "ask a human", never "no".
        """

        try:
            result = await executor.execute(
                context, definition, arguments, idempotency_key=idempotency_key
            )
        except Exception:
            return ActionExecutionResult.unknown_outcome("ACTION_OUTCOME_UNKNOWN")
        if (
            result.status is ActionExecutionStatus.UNKNOWN_OUTCOME
            and result.reconcile_revision_id is not None
            and getattr(context, "execution_origin", "API") != "EVALUATION"
        ):
            lookup = getattr(executor, "reconcile_remote", None)
            if lookup is not None:
                try:
                    # Receipt lookup is a separate read. It is still subject
                    # to the enclosing experiment fence, never a second WRITE.
                    fence = current_dispatch_fence()
                    if fence is not None and fence.consume is not None:
                        fence = fence.parent
                    with bind_dispatch_fence(fence):
                        async with asyncio.timeout(5):
                            confirmed = await lookup(
                                context,
                                definition,
                                result.reconcile_revision_id,
                                idempotency_key=idempotency_key,
                            )
                    if confirmed.status is ActionExecutionStatus.SUCCEEDED:
                        return confirmed
                except Exception:
                    pass
        return result


async def _find_ticket(
    session: AsyncSession, workspace_id: UUID, idempotency_key: str
) -> Ticket | None:
    return await session.scalar(
        select(Ticket).where(
            Ticket.workspace_id == workspace_id, Ticket.idempotency_key == idempotency_key
        )
    )


def _ticket_result(ticket: Ticket) -> ActionExecutionResult:
    return ActionExecutionResult.succeeded(
        {
            "ticket_id": str(ticket.id),
            "ticket_ref": ticket.ticket_ref,
            # This receipt describes the creation. Operators can change the
            # current status before a lost acknowledgement is reconciled.
            "status": "OPEN",
        }
    )


__all__ = [
    "CancelTicketActionExecutor",
    "ActionExecutionResult",
    "ActionExecutionStatus",
    "ActionExecutor",
    "ActionRegistry",
    "ActionRuntime",
    "CreateTicketActionExecutor",
]
