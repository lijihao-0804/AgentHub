"""Execute an agent run in the worker instead of inside the API request.

Until this task existed, ``apps/worker/tasks/`` held only reconciliation:
knowledge, approvals and evaluation all had a worker, but a *run* was executed
by the HTTP request that asked for it. That made the request the unit of
execution, which is why a client disconnect had to abort the run.

Executing here inverts it. The API prepares the run row and dispatches; the
worker executes and writes the event stream to ``agent_run_events``; the API
follows that log and serves SSE from it. No connection owns the run, so no
disconnect can end it, and any API process can serve any run's stream because
the log -- not a socket, and not a message broker -- is the delivery path.

Two deliberate decisions:

* **A queue message is not an authorization.** The message carries identifiers
  only. Permissions are re-derived here from the database through the same
  ``TenantService.get_workspace_access`` the API uses, so a forged or stale
  message cannot widen what the run may do -- and a membership revoked between
  dispatch and execution is honoured, not ignored.
* **The run is opened detached.** In the API a hub with no subscribers means
  everyone has left and the run should be aborted; here it is the normal state,
  because nobody is watching the worker.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import undefer

from apps.agent_run_composition import build_agent_run_service
from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime, worker_quotas
from packages.agent_runtime.event_store import append_run_terminal_event
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.run_transitions import mark_terminal
from packages.agent_runtime.runtime import AgentRunService
from packages.agent_runtime.runtime_service import with_run_research_profile
from packages.approvals.models import Approval
from packages.control_plane.services import TenantService
from packages.core.config.settings import Settings, get_settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext
from packages.memory.queue import CeleryMemoryWriteQueue


@celery_app.task(
    bind=True,
    name="agenthub.execute_agent_run",
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def execute_agent_run(_task, workspace_id: str, run_id: str, request_id: str) -> None:
    try:
        parsed_workspace_id = UUID(workspace_id)
        parsed_run_id = UUID(run_id)
    except ValueError:
        return
    settings = get_settings()
    run_in_worker_runtime(
        lambda factory: _execute_agent_run(
            settings,
            workspace_id=parsed_workspace_id,
            run_id=parsed_run_id,
            request_id=request_id,
            session_factory=factory,
        ),
        settings=settings,
    )


@celery_app.task(
    name="agenthub.resume_agent_run", ignore_result=True, acks_late=True, reject_on_worker_lost=True
)
def resume_agent_run(run_id: str, approval_id: str) -> None:
    settings = get_settings()
    run_in_worker_runtime(
        lambda factory: _resume_agent_run(
            settings,
            UUID(run_id),
            UUID(approval_id),
            session_factory=factory,
        ),
        settings=settings,
    )


async def _authorized_run_context(session, *, principal, run):
    try:
        context = (
            await TenantService().get_workspace_access(
                session,
                principal=principal,
                workspace_id=run.workspace_id,
            )
        ).context
    except AgentHubError as error:
        if error.status_code not in {403, 404}:
            raise
        return None
    if context is None or "agent_run" not in context.permissions:
        return None
    return with_run_research_profile(context, run)


async def _close_unowned_run(
    session, run: AgentRun, *, request_id: str, status: str, failure_code: str | None
) -> None:
    # The caller holds the Run lock. Even an expired owner belongs to lease recovery.
    if run.execution_owner:
        return
    mark_terminal(run, status, failure_code, datetime.now(UTC))
    run.event_log_complete = False
    await append_run_terminal_event(session, run, request_id=request_id)
    await session.commit()


async def _resume_agent_run(settings, run_id, approval_id, *, session_factory=None):
    engine = None
    if session_factory is None:
        engine, factory = create_database(settings.database_url)
    else:
        factory = session_factory
    try:
        async with factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(AgentRun.id == run_id, AgentRun.is_evaluation.is_(False))
                .with_for_update()
            )
            if (
                run is None
                or getattr(run, "is_evaluation", False)
                or run.status != "WAITING_APPROVAL"
                or run.waiting_approval_id not in (None, approval_id)
            ):
                return
            principal = PrincipalContext(
                request_id=f"resume:{run_id}",
                trace_id=f"resume:{run_id}",
                user_id=str(run.created_by),
            )
            context = await _authorized_run_context(
                session,
                principal=principal,
                run=run,
            )
            if context is None:
                await _close_unowned_run(
                    session,
                    run,
                    request_id=principal.request_id,
                    status="NEEDS_ATTENTION",
                    failure_code="RUN_ACTOR_ACCESS_REVOKED",
                )
                return
        await _build_service(settings, factory).resume(
            context, run_id=run_id, approval_id=approval_id
        )
    finally:
        if engine is not None:
            await engine.dispose()


async def _execute_agent_run(
    settings: Settings,
    *,
    workspace_id: UUID,
    run_id: UUID,
    request_id: str,
    session_factory=None,
) -> None:
    engine = None
    if session_factory is None:
        engine, factory = create_database(settings.database_url)
    else:
        factory = session_factory
    try:
        async with factory() as session:
            run = await session.scalar(
                select(AgentRun)
                .options(undefer(AgentRun.subtask_checkpoints))
                .where(
                    AgentRun.workspace_id == workspace_id,
                    AgentRun.id == run_id,
                    AgentRun.is_evaluation.is_(False),
                )
                .with_for_update()
            )
            if getattr(run, "is_evaluation", False):
                return
            if run is not None and run.status == "CANCEL_REQUESTED":
                if not run.execution_owner:
                    claim = await session.scalar(
                        select(Approval.id)
                        .where(
                            Approval.workspace_id == workspace_id,
                            Approval.run_id == run_id,
                            Approval.execution_status.in_({"CLAIMED", "UNKNOWN_OUTCOME"}),
                        )
                        .limit(1)
                    )
                    claimed = isinstance(claim, UUID)
                    await _close_unowned_run(
                        session,
                        run,
                        request_id=request_id,
                        status="NEEDS_ATTENTION" if claimed else "CANCELLED",
                        failure_code="ACTION_RECONCILIATION_REQUIRED" if claimed else None,
                    )
                return
            if run is None or run.status != "RUNNING":
                # Already executed, cancelled, or reconciled away. Re-running
                # would duplicate side effects that the run may already have
                # committed, so the safe response to an ambiguous redelivery is
                # to do nothing.
                return
            agent_version_id = run.agent_version_id
            input_text = run.input_text
            principal = PrincipalContext(
                request_id=request_id,
                trace_id=request_id,
                user_id=str(run.created_by),
            )
            context = await _authorized_run_context(
                session,
                principal=principal,
                run=run,
            )
            if context is None:
                await _close_unowned_run(
                    session,
                    run,
                    request_id=principal.request_id,
                    status="NEEDS_ATTENTION",
                    failure_code="RUN_ACTOR_ACCESS_REVOKED",
                )
                return
            # Detach with its attributes already loaded: the run object outlives
            # this session, and a lazy refresh on a closed session would fail.
            session.expunge(run)

        service = _build_service(settings, factory)
        hub = await service.open_stream(
            context,
            agent_version_id=agent_version_id,
            input_text=input_text,
            prepared_run=run,
            detached=True,
        )
        await hub.wait_closed()
    finally:
        if engine is not None:
            await engine.dispose()


def _build_service(settings: Settings, factory) -> AgentRunService:
    return build_agent_run_service(
        settings,
        factory,
        memory_writer=CeleryMemoryWriteQueue(celery_app),
        quotas=worker_quotas(settings),
    )


__all__ = ["execute_agent_run"]
