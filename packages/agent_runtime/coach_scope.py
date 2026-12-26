"""Run access after the coach route has verified the subject's thread binding."""

from uuid import UUID

from sqlalchemy import Row, String, and_, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from packages.agent_runtime.models import AgentRun, AgentVersion, RunStep
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.interactive import PRESENTATION_STATUSES
from packages.threads.coach_models import CoachBinding, thread_scope
from packages.threads.coach_requests import CoachRequest
from packages.threads.models import AgentThread, ThreadTurn


def ordinary_run():
    """Ordinary read surfaces cannot inspect a site-reserved run."""
    return thread_scope(AgentRun.thread_id)


def _not_found() -> AgentHubError:
    return AgentHubError("AGENT_RUN_NOT_FOUND", "The agent run was not found.", 404)


def _owned_runs(context: WorkspaceExecutionContext, thread_id: UUID, agent_id: UUID):
    if context.execution_origin != "API":
        raise _not_found()
    try:
        workspace_id = UUID(context.workspace_id)
        creator = UUID(context.user_id or "")
    except (AttributeError, TypeError, ValueError):
        raise _not_found() from None
    if not workspace_id.int or not creator.int:
        raise _not_found()

    # The forward Run -> Turn pointer is unique, the reverse one is not.
    other = aliased(ThreadTurn)
    ambiguous = select(other.id).where(
        other.workspace_id == workspace_id,
        other.agent_run_id == AgentRun.id,
        other.id != ThreadTurn.id,
    )
    return (
        select(AgentRun)
        .join(ThreadTurn, ThreadTurn.id == AgentRun.thread_turn_id)
        .join(AgentThread, AgentThread.id == ThreadTurn.thread_id)
        .join(AgentVersion, AgentVersion.id == AgentRun.agent_version_id)
        .where(
            AgentRun.workspace_id == workspace_id,
            AgentRun.created_by == creator,
            AgentRun.is_evaluation.is_(False),
            AgentRun.thread_id == AgentThread.id,
            AgentRun.resolved_spec_hash.is_not_distinct_from(AgentVersion.resolved_spec_hash),
            ThreadTurn.workspace_id == workspace_id,
            ThreadTurn.agent_run_id == AgentRun.id,
            ThreadTurn.agent_version_id == AgentVersion.id,
            ThreadTurn.user_input == AgentRun.input_text,
            ThreadTurn.legacy_recovery_required.is_(False),
            ~ambiguous.exists(),
            AgentThread.id == thread_id,
            AgentThread.workspace_id == workspace_id,
            AgentThread.created_by == creator,
            AgentThread.agent_id == agent_id,
            AgentVersion.workspace_id == workspace_id,
            AgentVersion.agent_id == agent_id,
        )
    )


def _reserved_runs(context: WorkspaceExecutionContext, thread_id: UUID, agent_id: UUID):
    # A general workspace Turn by the same service actor is not a Coach receipt.
    return (
        _owned_runs(context, thread_id, agent_id)
        .join(
            CoachRequest,
            and_(
                CoachRequest.workspace_id == ThreadTurn.workspace_id,
                CoachRequest.thread_id == ThreadTurn.thread_id,
                CoachRequest.client_token == ThreadTurn.client_token,
            ),
        )
        .join(
            CoachBinding,
            and_(
                CoachBinding.thread_id == AgentThread.id,
                CoachBinding.workspace_id == AgentThread.workspace_id,
                CoachBinding.actor_id == AgentThread.created_by,
                CoachBinding.agent_id == AgentThread.agent_id,
            ),
        )
        .where(AgentRun.resolved_spec_hash.is_not(None))
    )


def _live_runs(context: WorkspaceExecutionContext, thread_id: UUID, agent_id: UUID):
    return _reserved_runs(context, thread_id, agent_id).where(CoachBinding.revoked_at.is_(None))


def _status_columns():
    # Limit first by MODEL order, never by the presence of a marker. A later
    # unmarked or unsuccessful attempt must not revive a stale choice.
    # The API validates the complete label or view before exposing it.
    label = RunStep.safe_metadata["presentation_v1"].as_string()
    # A recorded tool proposal also disqualifies the step if execution never
    # incremented the Run counter. Never cast untrusted JSON text to an integer.
    tools = RunStep.safe_metadata["tool_count"].as_string()
    eligible = and_(
        RunStep.status == "SUCCEEDED",
        func.coalesce(cast(tools, String), "0") == "0",
    )
    last_model = (
        select(RunStep.id)
        .where(
            RunStep.workspace_id == AgentRun.workspace_id,
            RunStep.agent_run_id == AgentRun.id,
            RunStep.kind == "MODEL",
        )
        .order_by(RunStep.sequence_number.desc())
        .limit(1)
        .correlate(AgentRun)
    )
    final_choice = last_model.with_only_columns(
        case((and_(eligible, func.length(label).between(1, 24)), label))
    ).scalar_subquery()
    # Read only the outcome saved with this step. Older runs have no such
    # receipt and must never be re-planned from their question or answer.
    outcome = RunStep.safe_metadata["ui_status_v1"].as_string()
    # GET and selection replay share this gate. A negative receipt must
    # never revive stale component data, even if the JSON happens to validate.
    has_view = and_(eligible, outcome.is_(None) | (outcome == "delivered"))
    final_view = last_model.with_only_columns(
        case((has_view, RunStep.coach_view))
    ).scalar_subquery()
    final_status = last_model.with_only_columns(
        case((and_(eligible, outcome.in_(PRESENTATION_STATUSES)), outcome))
    ).scalar_subquery()
    succeeded = AgentRun.status == "SUCCEEDED"
    presentable = and_(succeeded, AgentRun.tool_call_count == 0)
    return (
        AgentRun.id,
        AgentRun.thread_id,
        AgentRun.agent_version_id,
        AgentRun.status,
        AgentRun.total_tokens,
        AgentRun.total_input_tokens,
        AgentRun.total_output_tokens,
        AgentRun.model_step_count,
        AgentRun.tool_call_count,
        case((succeeded, AgentRun.final_output)).label("final_output"),
        AgentRun.failure_code,
        case((presentable, final_choice)).label("presentation_kind"),
        case((presentable, final_view)).label("interactive_view"),
        case((presentable, final_status)).label("presentation_status"),
    )


async def resolve_coach_turn(
    factory: async_sessionmaker[AsyncSession],
    context: WorkspaceExecutionContext,
    *,
    thread_id: UUID,
    agent_id: UUID,
    client_token: str,
) -> tuple[UUID, UUID]:
    """Recover lost response headers without creating a Turn or dispatching a Run."""
    query = (
        _live_runs(context, thread_id, agent_id)
        .with_only_columns(AgentRun.id, AgentRun.thread_turn_id)
        .where(ThreadTurn.client_token == client_token)
    )
    async with factory() as session:
        link = (await session.execute(query)).one_or_none()
    if link is None:
        raise _not_found()
    return link[0], link[1]


async def require_coach_run(
    session_factory: async_sessionmaker[AsyncSession],
    context: WorkspaceExecutionContext,
    *,
    thread_id: UUID,
    agent_id: UUID,
    run_id: UUID,
    live_request: bool = False,
    status_only: bool = False,
) -> AgentRun | Row:
    """Require both links. HTTP readers also require an active reserved Coach request."""
    scope = _live_runs if live_request or status_only else _owned_runs
    query = scope(context, thread_id, agent_id).where(AgentRun.id == run_id)
    async with session_factory() as session:
        if status_only:
            run = (await session.execute(query.with_only_columns(*_status_columns()))).one_or_none()
        else:
            run = await session.scalar(query)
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
    # One incomplete Turn between prepare and attach must not prevent the
    # cancellation of every other proven Run on the revoked thread.
    query = (
        _reserved_runs(context, thread_id, agent_id)
        .with_only_columns(AgentRun.id)
        .where(
            CoachBinding.revoked_at.is_not(None),
            AgentRun.status.in_(("RUNNING", "CANCEL_REQUESTED")),
        )
    )
    async with session_factory() as session:
        return list(await session.scalars(query))
