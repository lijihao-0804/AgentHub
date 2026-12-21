"""Capabilities supplied at composition time. The caller owns the transaction."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol
from uuid import UUID

from packages.core.errors.exceptions import AgentHubError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from packages.agent_runtime.frozen import FrozenAgentSpec
    from packages.agent_runtime.models import AgentRun
    from packages.model_gateway.run_budget_adapter import ModelAttemptBudget


class RunGovernancePort(Protocol):
    async def restore_origin(
        self, session: AsyncSession, *, workspace_id: UUID, agent_run_id: UUID, actor_id: UUID
    ) -> str: ...

    async def bind_pilot(
        self, session: AsyncSession, run: AgentRun, spec: FrozenAgentSpec | None
    ) -> None: ...

    async def pilot_attempt(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        run: AgentRun,
        spec: FrozenAgentSpec,
        model_round: int,
        execution_owner: str | None,
    ) -> ModelAttemptBudget | None: ...

    async def model_dispatch_scope(
        self, session: AsyncSession, *, workspace_id: UUID, run_id: UUID, actor_id: UUID
    ) -> str: ...

    async def record_model_attempt(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        run_id: UUID,
        actor_id: UUID,
        dispatch_scope: str | None,
        sequence_number: int,
        kind: str,
        status: str,
        actor_role: str,
        inference_origin: str,
    ) -> None: ...


async def lock_origin_for_binding(
    session: AsyncSession, *, workspace_id: UUID, agent_run_id: UUID
) -> None:
    """Match approval lock order (Run, binding) when a legacy Run needs marking."""
    from sqlalchemy import select

    from packages.agent_runtime.models import AgentRun

    await session.scalar(
        select(AgentRun.id)
        .where(
            AgentRun.workspace_id == workspace_id,
            AgentRun.id == agent_run_id,
            AgentRun.is_evaluation.is_(False),
        )
        .with_for_update()
    )


async def mark_evaluation_run(
    session: AsyncSession, *, workspace_id: UUID, agent_run_id: UUID
) -> None:
    """Latch origin in the binding transaction. Policy-only IDs have no Run to update."""
    from sqlalchemy import update

    from packages.agent_runtime.models import AgentRun

    await session.execute(
        update(AgentRun)
        .where(
            AgentRun.workspace_id == workspace_id,
            AgentRun.id == agent_run_id,
            AgentRun.is_evaluation.is_(False),
        )
        .values(is_evaluation=True)
    )


def require_governance(port: RunGovernancePort | None) -> RunGovernancePort:
    if port is None:
        raise AgentHubError(
            "EVALUATION_BINDING_UNAVAILABLE", "Cannot verify run execution origin.", 503
        )
    return port
