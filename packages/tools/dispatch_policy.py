"""Consumer-owned contract for additional restrictions on evaluated tool calls."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import DispatchFence, check_dispatch
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.tools.contracts import ToolDefinition


@dataclass(slots=True, kw_only=True)
class ClaimedReadFence(DispatchFence):
    claim: tuple[UUID, UUID]
    restore_context: Callable[
        [AsyncSession, WorkspaceExecutionContext], Awaitable[WorkspaceExecutionContext]
    ]

    async def take(self) -> bool:
        # Pooled transports may send long after handler admission. A read
        # rechecks ownership each time without consuming a write permit.
        return await self.allowed()


@dataclass(frozen=True)
class DispatchRequest:
    context: WorkspaceExecutionContext
    agent_run_id: UUID | None
    definition: ToolDefinition
    arguments: Mapping[str, Any]
    source: Literal["tool_runtime", "action_runtime"]
    execution_id: str
    logical_action_id: str | None
    evidence_scope: str | None = None


@dataclass(frozen=True)
class DispatchDecision:
    disposition: Literal["LEGACY", "ALLOW", "DENY", "SIMULATED"]
    reason: str = ""
    simulated_data: dict[str, Any] | None = None
    evidence_scope: str | None = None


class ToolDispatchPolicy(Protocol):
    """The caller owns each transaction. A decision never grants an RBAC permission."""

    async def authorize(
        self, session: AsyncSession, request: DispatchRequest
    ) -> DispatchDecision: ...

    async def record_result(
        self,
        session: AsyncSession,
        request: DispatchRequest,
        *,
        status: str,
        simulated: bool,
        knowledge_count: int | None,
    ) -> None: ...


class DispatchEnforcement:
    """Shared pre-dispatch transaction and independent post-execution evidence."""

    session_factory: async_sessionmaker[AsyncSession]
    tool_policy: ToolDispatchPolicy | None

    @staticmethod
    def _requires_policy(context: WorkspaceExecutionContext, run_id: UUID | None) -> bool:
        return run_id is not None or getattr(context, "execution_origin", "API") == "EVALUATION"

    async def _evaluation_pep(self, request: DispatchRequest) -> DispatchDecision | None:
        await check_dispatch()
        if request.agent_run_id is None:
            raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
        if getattr(request.context, "execution_origin", "API") != "EVALUATION":
            raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Evaluation origin mismatch.", 409)
        if self.tool_policy is None:
            raise AgentHubError("EVALUATION_DISPATCH_DENIED", "Tool policy unavailable.", 409)
        async with self.session_factory() as session:
            decision = await self.tool_policy.authorize(session, request)
            await session.commit()
        if decision.disposition in ("ALLOW", "LEGACY"):
            return decision if decision.evidence_scope is not None else None
        if decision.disposition == "SIMULATED" and decision.simulated_data is not None:
            return decision
        raise AgentHubError(
            "EVALUATION_DISPATCH_DENIED", f"Evaluation dispatch denied: {decision.reason}.", 409
        )

    async def _authorize_dispatch(
        self, request: DispatchRequest
    ) -> tuple[DispatchRequest, dict[str, Any] | None]:
        decision = await self._evaluation_pep(request)
        await check_dispatch()
        if decision is None:
            return request, None
        return (
            replace(request, evidence_scope=decision.evidence_scope),
            decision.simulated_data if decision.disposition == "SIMULATED" else None,
        )

    async def _record_result(
        self,
        request: DispatchRequest,
        status: str,
        *,
        simulated: bool,
        knowledge_count: int | None = None,
    ) -> None:
        if self.tool_policy is None:
            return
        try:
            async with self.session_factory() as session:
                await self.tool_policy.record_result(
                    session,
                    request,
                    status=status,
                    simulated=simulated,
                    knowledge_count=knowledge_count,
                )
                await session.commit()
        except Exception:
            # A lost receipt must never turn a completed write into a retry.
            logging.getLogger(__name__).warning("tool_result_evidence_record_failed")
