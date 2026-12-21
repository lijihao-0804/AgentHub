"""Cancel after AgentRun commit, with either a live or an expired lease."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.evaluation.models import EvaluationExperimentCaseResult, EvaluationExperimentRun
from packages.evaluation.runner import ExperimentRunner, reconcile_experiment_runs
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from tests.integration import test_m7c_experiment_runner as base

db_factory = base.db_factory
migrated_database = base.migrated_database
pytestmark = base.pytestmark


async def _runtime(db_factory):
    gateway = base.ScriptedGateway(
        [
            ModelResponse(
                content="answer-case-0",
                provider="fake",
                model="frozen-model-a",
                usage=ModelUsage(
                    input_tokens=10, output_tokens=5, total_tokens=15, cached_tokens=0
                ),
            )
        ]
    )
    async with db_factory() as session:
        seed = await base._seed(session, label=f"r8-{uuid4().hex}")
        run = await base._ready_run(session, seed, category="KNOWLEDGE_QA", case_count=1)
        driver = AgentRuntimeEvaluationDriver(
            AgentRunService(db_factory, model_gateway_factory=lambda _: gateway, **run_policies()),
            AsyncMock(return_value=base._manager_context(seed)),
        )
        runner = ExperimentRunner(db_factory, driver=driver)
    return run, runner, gateway


@pytest.mark.asyncio
@pytest.mark.parametrize("worker", ["1", "2"])
async def test_cancel_after_terminal_run(db_factory, monkeypatch, worker):
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", worker * 40)
    run, runner, gateway = await _runtime(db_factory)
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
        assert await runner.cancel(session, run_id=run.id)

    queue = AsyncMock()
    for _ in range(2):
        await reconcile_experiment_runs(db_factory, queue=queue, settings=Settings(testing=True))
        async with db_factory() as session:
            parent = await session.get(EvaluationExperimentRun, run.id)
            row = await session.get(EvaluationExperimentCaseResult, case.id)
            assert parent.status == "CANCELLED" and parent.git_commit == "1" * 40
            assert row.agent_run_id == live.agent_run_id
            if worker == "1":
                assert row.status == "SUCCEEDED"
                for key in ("answer_hash", "trajectory_steps"):
                    assert row.observation[key] == live.observation[key]
                assert row.observation["cost_status"] == "KNOWN"
                assert row.cost_currency == "USD"
                assert await runner._run_usage(session, run_id=run.id) == (Decimal("0.000002"), 15)
            else:
                assert row.status == "FAILED"
                assert row.failure_code == "EXPERIMENT_REPRODUCIBILITY_VIOLATION"
    assert len(gateway.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["monitor_first", "cancel_first", "settle_first"])
async def test_active_worker_cancel_at_settlement(db_factory, monkeypatch, order):
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", "1" * 40)
    run, runner, gateway = await _runtime(db_factory)
    complete = runner.complete_case
    observed = []

    async def cancel():
        async with db_factory() as session:
            assert await runner.cancel(session, run_id=run.id)

    async def inject(session, **kwargs):
        observed.append(kwargs["observation"])
        if order == "settle_first":
            written = await complete(session, **kwargs)
            await cancel()
            return written
        await cancel()
        if order == "monitor_first":
            # Only the real dispatch monitor can interrupt this worker.
            await asyncio.Event().wait()
        return await complete(session, **kwargs)

    monkeypatch.setattr(runner, "complete_case", inject)
    async with asyncio.timeout(15):
        await runner.execute(run_id=run.id, owner="live", settings=Settings(testing=True))
    assert len(observed) == len(gateway.requests) == 1
    async with db_factory() as session:
        parent = await session.get(EvaluationExperimentRun, run.id)
        assert parent.status == "CANCELLED" and parent.lease_owner is None
        rows = list(
            await session.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.experiment_run_id == run.id
                )
            )
        )
        assert sorted(row.status for row in rows) == ["CANCELLED", "SUCCEEDED"]
        settled = next(row for row in rows if row.status == "SUCCEEDED")
        assert settled.agent_run_id == observed[0].agent_run_id
        for key in ("answer_hash", "trajectory_steps"):
            assert settled.observation[key] == observed[0].observation[key]
        if order == "monitor_first":
            assert "timing" in settled.observation["recovery_missing_fields"]
        if order == "settle_first":
            assert "recovery_missing_fields" not in settled.observation
        assert settled.cost_currency == "USD"
        assert await runner._run_usage(session, run_id=run.id) == (Decimal("0.000002"), 15)
