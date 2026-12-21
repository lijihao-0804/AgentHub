"""Cancellation must leave old case claims visible to reconciliation."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.control_plane.rbac import EVALUATION_RUN
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperimentCaseResult, EvaluationExperimentRun
from packages.evaluation.runner import ExperimentRunner, reconcile_experiment_runs
from tests.integration import test_r8_eval_cancel as recovery
from tests.integration.test_m4c_agent_runtime import _context as workspace_context

db_factory = recovery.db_factory
migrated_database = recovery.migrated_database


def _context(run):
    return SimpleNamespace(workspace_id=str(run.workspace_id), permissions={EVALUATION_RUN})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "running_case", "expected"),
    [
        ("QUEUED", True, "CANCEL_REQUESTED"),
        ("QUEUED", False, "CANCELLED"),
        ("RUNNING", True, "CANCEL_REQUESTED"),
        ("CANCEL_REQUESTED", True, "CANCEL_REQUESTED"),
        ("SUCCEEDED", False, "SUCCEEDED"),
    ],
)
@pytest.mark.parametrize("entry", ["api", "runner"])
async def test_api_cancel_locked_state(status, running_case, expected, entry):
    run = SimpleNamespace(id=uuid4(), workspace_id=uuid4(), status=status, completed_at=None)
    session = AsyncMock()
    session.scalar.side_effect = [run, uuid4() if running_case else None]
    if entry == "api":
        result = await ExperimentService().request_run_cancel(
            session, context=_context(run), run_id=run.id
        )
        assert result is run
    else:
        changed = await ExperimentRunner(AsyncMock()).cancel(session, run_id=run.id)
        assert changed == (status in {"QUEUED", "RUNNING"})
    assert run.status == expected
    assert (run.completed_at is not None) == (expected == "CANCELLED")
    assert session.execute.await_count == int(expected == "CANCELLED")
    session.commit.assert_awaited_once_with()


@pytest.mark.integration
@pytest.mark.skipif(not recovery.base.TEST_DATABASE_URL, reason="isolated PostgreSQL required")
@pytest.mark.asyncio
@pytest.mark.parametrize("worker", ["1", "2"])
async def test_requeued_api_cancel_recovers_committed_case_once(db_factory, worker):
    run, runner, gateway = await recovery._runtime(db_factory)
    context = workspace_context(run.created_by, run.workspace_id, uuid4()).model_copy(
        update={"permissions": frozenset({EVALUATION_RUN})}
    )
    async with db_factory() as session:
        await runner.prepare_run(session, run_id=run.id)
        assert await runner.claim_run(session, run_id=run.id, owner="lost", lease_seconds=120)
        current = await session.get(EvaluationExperimentRun, run.id, populate_existing=True)
        case = await runner.claim_case(
            session, run_id=run.id, owner="lost", generation=current.lease_generation
        )
    live = await runner._drive_case(current, case, asyncio.Event())
    async with db_factory() as session:
        expired = await session.get(EvaluationExperimentRun, run.id)
        expired.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()

    queue = AsyncMock()
    settings = Settings(testing=True)
    build = StaticBuildIdentityProvider(worker * 40)

    async def reconcile():
        return await reconcile_experiment_runs(
            db_factory, queue=queue, settings=settings, build_identity_provider=build
        )

    assert run.id in await reconcile()
    service = ExperimentService()
    async with db_factory() as session:
        wrong = context.model_copy(update={"workspace_id": str(uuid4())})
        with pytest.raises(AgentHubError) as missing:
            await service.request_run_cancel(session, context=wrong, run_id=run.id)
        assert missing.value.code == "EVALUATION_EXPERIMENT_RUN_NOT_FOUND"

    async with db_factory() as session:
        parent = await session.get(EvaluationExperimentRun, run.id)
        assert parent.status == "QUEUED" and parent.lease_owner is None
        assert (await session.get(EvaluationExperimentCaseResult, case.id)).status == "RUNNING"
        for _ in range(2):
            requested = await service.request_run_cancel(session, context=context, run_id=run.id)
            assert requested.status == "CANCEL_REQUESTED" and requested.completed_at is None

    for _ in range(2):
        assert run.id not in await reconcile()
        async with db_factory() as session:
            parent = await session.get(EvaluationExperimentRun, run.id)
            assert parent.status == "CANCELLED" and parent.completed_at is not None
            assert parent.git_commit == "1" * 40
            row = await session.get(EvaluationExperimentCaseResult, case.id)
            assert row.agent_run_id == live.agent_run_id
            other = await session.scalar(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.experiment_run_id == run.id,
                    EvaluationExperimentCaseResult.id != case.id,
                )
            )
            assert other.status == "CANCELLED"
            if worker == "1":
                assert row.status == "SUCCEEDED"
                assert row.observation["answer_hash"] == live.observation["answer_hash"]
                assert row.observation["cost_status"] == "KNOWN" and row.cost_currency == "USD"
                assert await runner._run_usage(session, run_id=run.id) == (Decimal("0.000002"), 15)
            else:
                assert row.status == "FAILED"
                assert row.failure_code == "EXPERIMENT_REPRODUCIBILITY_VIOLATION"
    assert len(gateway.requests) == 1
