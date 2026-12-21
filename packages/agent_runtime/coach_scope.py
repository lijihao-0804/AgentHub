"""Run access after the coach route has verified the subject's thread binding."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.threads.models import AgentThread, ThreadTurn


def _not_found() -> AgentHubError:
    return AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)


async def require_coach_run(
    session_factory: async_sessionmaker[AsyncSession],
    context: WorkspaceExecutionContext,
    *,
    thread_id: UUID,
    agent_id: UUID,
    run_id: UUID,
) -> AgentRun:
    """Require an online run linked both ways to the bound service-owned thread."""
    if context.execution_origin != "API":
        raise _not_found()
    try:
        workspace_id = UUID(context.workspace_id)
        creator = UUID(context.user_id or "")
    except ValueError:
        raise _not_found() from None

    async with session_factory() as session:
        run = await session.scalar(
            select(AgentRun)
            .join(ThreadTurn, ThreadTurn.id == AgentRun.thread_turn_id)
            .join(AgentThread, AgentThread.id == ThreadTurn.thread_id)
            .join(AgentVersion, AgentVersion.id == AgentRun.agent_version_id)
            .where(
                AgentRun.id == run_id,
                AgentRun.workspace_id == workspace_id,
                AgentRun.created_by == creator,
                AgentRun.is_evaluation.is_(False),
                AgentRun.thread_id == AgentThread.id,
                ThreadTurn.workspace_id == workspace_id,
                ThreadTurn.agent_run_id == AgentRun.id,
                ThreadTurn.agent_version_id == AgentVersion.id,
                ThreadTurn.user_input == AgentRun.input_text,
                ThreadTurn.legacy_recovery_required.is_(False),
                AgentThread.id == thread_id,
                AgentThread.workspace_id == workspace_id,
                AgentThread.created_by == creator,
                AgentThread.agent_id == agent_id,
                AgentVersion.workspace_id == workspace_id,
                AgentVersion.agent_id == agent_id,
            )
        )
    if run is None:
        raise _not_found()
    return run


async def active_coach_runs(
    session_factory: async_sessionmaker[AsyncSession],
    context: WorkspaceExecutionContext,
    *,
    thread_id: UUID,
    agent_id: UUID,
) -> list[UUID]:
    """Find cancellable runs after an authorized, durable thread revocation."""
    async with session_factory() as session:
        ids = await session.scalars(
            select(AgentRun.id).where(
                AgentRun.workspace_id == UUID(context.workspace_id),
                AgentRun.thread_id == thread_id,
                AgentRun.created_by == UUID(context.user_id or ""),
                AgentRun.is_evaluation.is_(False),
                AgentRun.status == "RUNNING",
            )
        )
        candidates = list(ids)
    for run_id in candidates:
        await require_coach_run(
            session_factory, context, thread_id=thread_id, agent_id=agent_id, run_id=run_id
        )
    return candidates
