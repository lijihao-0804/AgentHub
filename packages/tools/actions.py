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

from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import check_dispatch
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


class ActionRegistry:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        overrides: dict[str, ActionExecutor] | None = None,
        mcp_executor: ActionExecutor | None = None,
    ) -> None:
        self._executors: dict[str, ActionExecutor] = {
            "create_ticket": CreateTicketActionExecutor(session_factory)
        }
        if overrides:
            self._executors.update(overrides)
        self._mcp_executor = mcp_executor

    def resolve(self, identity: str) -> ActionExecutor | None:
        return self._executors.get(identity)

    def register_opt_in(self, identity: str, executor: ActionExecutor) -> None:
        """Register a scoped action executor during explicit runtime composition."""
        if (
            not isinstance(identity, str)
            or not identity.strip()
            or not callable(getattr(executor, "execute", None))
        ):
            raise ValueError("ACTION_EXECUTOR_REGISTRATION_INVALID")
        if identity in self._executors:
            raise ValueError("ACTION_EXECUTOR_ALREADY_REGISTERED")
        self._executors[identity] = executor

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
    ) -> None:
        self.session_factory = session_factory
        self.registry = registry or ActionRegistry(
            session_factory=session_factory, mcp_executor=mcp_executor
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
            from packages.evaluation.policy.binding import load_binding

            async with self.session_factory() as config_session:
                server_config = await server_config_for_definition(config_session, definition)
                binding = await load_binding(
                    config_session,
                    workspace_id=UUID(str(context.workspace_id)),
                    agent_run_id=evaluation_agent_run_id,
                )
                if binding is not None and binding.environment_instance_id is not None:
                    environment_instance = {
                        "environment_instance_id": str(binding.environment_instance_id)
                    }
        destination = resolve_destination(
            definition,
            arguments,
            server_config=server_config,
            environment_instance=environment_instance,
        )

        if evaluation_agent_run_id is not None:
            from sqlalchemy import select

            from packages.evaluation.models import (
                EvaluationExperimentCaseResult,
                EvaluationExperimentRun,
            )
            from packages.evaluation.policy.binding import load_binding

            async with self.session_factory() as probe:
                binding = await load_binding(
                    probe,
                    workspace_id=UUID(str(context.workspace_id)),
                    agent_run_id=evaluation_agent_run_id,
                )
                if binding is None:
                    experiment_run_id = await probe.scalar(
                        select(EvaluationExperimentCaseResult.experiment_run_id).where(
                            EvaluationExperimentCaseResult.workspace_id
                            == UUID(str(context.workspace_id)),
                            EvaluationExperimentCaseResult.agent_run_id == evaluation_agent_run_id,
                        )
                    )
                    if experiment_run_id is not None:
                        bound_policy = await probe.scalar(
                            select(EvaluationExperimentRun.execution_policy_version_id).where(
                                EvaluationExperimentRun.workspace_id
                                == UUID(str(context.workspace_id)),
                                EvaluationExperimentRun.id == experiment_run_id,
                            )
                        )
                        if bound_policy is None:
                            # Historical (pre-policy) evaluation runs keep legacy Runtime semantics.
                            return None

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
                )
                if decision.decision == "ALLOW" and decision.permit_id is not None:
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
    "ActionExecutionResult",
    "ActionExecutionStatus",
    "ActionExecutor",
    "ActionRegistry",
    "ActionRuntime",
    "CreateTicketActionExecutor",
]
