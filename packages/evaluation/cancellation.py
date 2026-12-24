"""Experiment cancellation shared by the workspace API and trusted runner."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.approval_wait import cancel_locked_wait
from packages.agent_runtime.models import AgentRun
from packages.evaluation.models import (
    EvaluationCaseResultStatus,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentRunStatus,
    InteractiveEpisodeTurn,
)
from packages.evaluation.policy.models import EvaluationRunBinding


async def close_approval_wait(
    session: AsyncSession,
    *,
    run: EvaluationExperimentRun,
    case: EvaluationExperimentCaseResult,
    agent_run: AgentRun,
    turn: InteractiveEpisodeTurn | None = None,
) -> bool:
    """Close a verified wait under the experiment, case and AgentRun locks."""
    if (
        agent_run.status != "WAITING_APPROVAL"
        or run.status != EvaluationExperimentRunStatus.CANCEL_REQUESTED
        or run.execution_policy_version_id is None
        or agent_run.created_by != run.created_by
        or case.workspace_id != run.workspace_id
        or agent_run.workspace_id != run.workspace_id
        or case.experiment_run_id != run.id
        or case.status != EvaluationCaseResultStatus.RUNNING
    ):
        return False
    if turn is None:
        if case.agent_run_id != agent_run.id:
            return False
    elif (
        turn.workspace_id != case.workspace_id
        or turn.case_id != case.id
        or turn.agent_run_id != agent_run.id
        or turn.thread_turn_id != agent_run.thread_turn_id
        or turn.dispatch_status != "DISPATCH_INTENT"
        or agent_run.execution_owner is not None
        or (turn.turn_index == 0 and case.agent_run_id != agent_run.id)
    ):
        return False
    # A case link alone cannot authorize changing an online AgentRun.
    binding = await session.scalar(
        select(EvaluationRunBinding.id)
        .where(
            EvaluationRunBinding.workspace_id == run.workspace_id,
            EvaluationRunBinding.agent_run_id == agent_run.id,
            EvaluationRunBinding.experiment_run_id == run.id,
            EvaluationRunBinding.case_result_id == case.id,
            EvaluationRunBinding.policy_version_id == run.execution_policy_version_id,
            EvaluationRunBinding.principal_id == run.created_by,
            EvaluationRunBinding.origin == "EVALUATION",
        )
        .with_for_update(read=True)
    )
    if binding is None:
        return False
    return await cancel_locked_wait(
        session,
        workspace_id=run.workspace_id,
        agent_run=agent_run,
        request_id=f"evaluation:{run.id}",
    )


async def request_cancellation(
    session: AsyncSession, *, run_id: UUID, workspace_id: UUID | None, context=None
) -> tuple[EvaluationExperimentRun | None, bool]:
    """Lock the run before touching cases. The caller owns the commit."""
    statement = select(EvaluationExperimentRun).where(EvaluationExperimentRun.id == run_id)
    if workspace_id is not None:
        statement = statement.where(EvaluationExperimentRun.workspace_id == workspace_id)
    run = await session.scalar(
        statement.with_for_update().execution_options(populate_existing=True)
    )
    if run is None:
        return None, False
    if getattr(run, "external_execution", None) is not None:
        from packages.evaluation.external import close_external, require_writer

        # Terminal retries must enforce the same ownership as the original cancel.
        if context is None or require_writer(context) != run.created_by:
            return None, False
        if run.status != EvaluationExperimentRunStatus.RUNNING:
            return run, False
        await close_external(session, run, now=datetime.now(UTC), cancelled=True)
        return run, True
    if run.status not in (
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
