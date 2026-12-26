"""Rescore dispatch. Pending rows with a dispatch marker double as a retryable outbox."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import Float, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.history.models import EvaluationScoringRun as Run
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.models import EvaluationExperimentRun

RESCORE_TASK = "agenthub.execute_scoring_run"
STALE_SECONDS = 300


def _native_source_exists():
    return (
        select(EvaluationExperimentRun.id)
        .where(
            EvaluationExperimentRun.workspace_id == Run.workspace_id,
            EvaluationExperimentRun.id == Run.source_experiment_run_id,
            EvaluationExperimentRun.external_execution.is_(None),
            EvaluationExperimentRun.external_request_id.is_(None),
        )
        .exists()
    )


def progress(run: Run) -> str:
    if run.state != "PENDING":
        return run.state
    return run.metrics_snapshot.get("dispatch_phase", "PENDING")


async def get_run(session: AsyncSession, workspace_id: UUID, run_id: UUID, *, lock=False) -> Run:
    query = select(Run).where(
        Run.workspace_id == workspace_id, Run.id == run_id, _native_source_exists()
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    run = await session.scalar(query)
    if run is None:
        raise AgentHubError(
            "EVALUATION_SCORING_RUN_NOT_FOUND", "The scoring run was not found.", 404
        )
    return run


async def dispatch(session: AsyncSession, workspace_id: UUID, run_id: UUID, broker) -> Run:
    run = await get_run(session, workspace_id, run_id)
    if progress(run) != "PENDING":
        return run
    run = await get_run(session, workspace_id, run_id, lock=True)
    if progress(run) != "PENDING":
        return run
    run.metrics_snapshot = {
        **run.metrics_snapshot,
        "dispatch_phase": "QUEUED",
        "dispatch_at": time.time(),
    }
    await session.commit()
    try:
        await asyncio.wait_for(publish(broker, workspace_id, run_id), timeout=2)
    except Exception:
        # The committed intent survives transport failure and ambiguous acknowledgements.
        logging.getLogger(__name__).warning("Rescore publication deferred to reconciliation")
    return run


async def publish(broker, workspace_id: UUID, run_id: UUID) -> None:
    await asyncio.to_thread(
        broker.send_task,
        RESCORE_TASK,
        args=[str(workspace_id), str(run_id)],
        ignore_result=True,
        retry=False,
    )


async def reconcile(session: AsyncSession, broker) -> None:
    stamp = Run.metrics_snapshot["dispatch_at"].astext.cast(Float)
    rows = list(
        await session.scalars(
            select(Run)
            .where(
                _native_source_exists(),
                Run.state == "PENDING",
                Run.metrics_snapshot["dispatch_phase"].astext.in_(("QUEUED", "RUNNING")),
                stamp < time.time() - STALE_SECONDS,
            )
            .order_by(stamp)
            .limit(50)
            .with_for_update(skip_locked=True)
        )
    )
    ids = [(row.workspace_id, row.id) for row in rows]
    for row in rows:
        row.metrics_snapshot = {**row.metrics_snapshot, "dispatch_at": time.time()}
    await session.commit()
    for workspace_id, run_id in ids:
        try:
            await publish(broker, workspace_id, run_id)
        except Exception:
            # All rows were marked together. A single failed send must not starve
            # subsequent workspaces until the next stale interval.
            logging.getLogger(__name__).warning("Rescore republication deferred")


async def execute(
    session: AsyncSession,
    workspace_id: UUID,
    run_id: UUID,
    *,
    authorize: Callable[[AsyncSession, UUID, UUID], Awaitable[bool]] | None = None,
) -> None:
    run = await get_run(session, workspace_id, run_id, lock=True)
    if progress(run) == "QUEUED":
        run.metrics_snapshot = {
            **run.metrics_snapshot,
            "dispatch_phase": "RUNNING",
            "dispatch_at": time.time(),
        }
        await session.commit()
        run = await get_run(session, workspace_id, run_id, lock=True)
    if progress(run) != "RUNNING":
        return
    # Hold the row lock across verification, computation and the final write.
    try:
        async with session.begin_nested():
            # QUEUED -> RUNNING commits and releases locks. Recheck the persisted
            # creator here, including on redelivery, until the scoring write commits.
            if authorize is not None and (
                not isinstance(run.created_by, UUID)
                or not await authorize(session, workspace_id, run.created_by)
            ):
                raise AgentHubError("FORBIDDEN", "Scoring access was revoked.", 403)
            await ScoringRunService(session).execute_rescore(
                workspace_id=workspace_id, scoring_run_id=run_id
            )
    except AgentHubError as exc:
        run.state = "FAILED"
        run.metrics_snapshot = {"error_code": exc.code}
    except (ValueError, TypeError, ArithmeticError, KeyError):
        run.state = "FAILED"
        run.metrics_snapshot = {"error_code": "EVALUATION_RESCORE_INVALID_DATA"}
    await session.commit()
