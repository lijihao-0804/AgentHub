"""Experiment cancellation shared by the workspace API and trusted runner."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.evaluation.models import (
    EvaluationCaseResultStatus,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentRunStatus,
)


async def request_cancellation(
    session: AsyncSession, *, run_id: UUID, workspace_id: UUID | None
) -> tuple[EvaluationExperimentRun | None, bool]:
    """Lock the run before touching cases. The caller owns the commit."""
    statement = select(EvaluationExperimentRun).where(EvaluationExperimentRun.id == run_id)
    if workspace_id is not None:
        statement = statement.where(EvaluationExperimentRun.workspace_id == workspace_id)
    run = await session.scalar(
        statement.with_for_update().execution_options(populate_existing=True)
    )
    if run is None or run.status not in (
        EvaluationExperimentRunStatus.QUEUED,
        EvaluationExperimentRunStatus.RUNNING,
    ):
        return run, False

    # Requeue clears the lease but leaves claims from the previous generation.
    # Only settlement can close those cases and account for committed AgentRuns.
    case = EvaluationExperimentCaseResult
    scope = (case.workspace_id == run.workspace_id, case.experiment_run_id == run.id)
    if (
        run.status == EvaluationExperimentRunStatus.RUNNING
        or await session.scalar(
            select(case.id)
            .where(*scope, case.status == EvaluationCaseResultStatus.RUNNING)
            .limit(1)
        )
        is not None
    ):
        run.status = EvaluationExperimentRunStatus.CANCEL_REQUESTED
    else:
        run.status = EvaluationExperimentRunStatus.CANCELLED
        run.completed_at = datetime.now(UTC)
        await session.execute(
            update(case)
            .where(*scope, case.status == EvaluationCaseResultStatus.PENDING)
            .values(status=EvaluationCaseResultStatus.CANCELLED, completed_at=run.completed_at)
        )
    return run, True
