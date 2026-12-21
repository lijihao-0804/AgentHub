from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.config.settings import Settings
from packages.evaluation.models import (
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
)
from packages.evaluation.runner import ExperimentRunner
from tests.integration import test_m7c_experiment_runner as base

db_factory = base.db_factory
migrated_database = base.migrated_database
pytestmark = base.pytestmark


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("worker", ["1" * 40, "2" * 40, ""])
async def test_worker_build_on_delivery_and_expired_lease(db_factory, monkeypatch, resume, worker):
    async with db_factory() as session:
        seed = await base._seed(session, label=f"e1-{uuid4().hex}")
        run = await base._ready_run(session, seed)
        assert run.git_commit == "1" * 40
    driver = base._CountingDriver()
    runner = ExperimentRunner(db_factory, driver=driver)
    matches = worker == run.git_commit
    if resume:
        async with db_factory() as session:
            await runner.prepare_run(session, run_id=run.id)
            assert await runner.claim_run(session, run_id=run.id, owner="old", lease_seconds=60)
            if not matches:
                assert await runner.claim_case(session, run_id=run.id, owner="old")
            previous = await session.get(EvaluationExperimentRun, run.id)
            previous.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", worker)
    await runner.execute(run_id=run.id, owner="new", settings=Settings(testing=True))

    async with db_factory() as session:
        stored = await session.get(EvaluationExperimentRun, run.id)
        experiment = await session.get(EvaluationExperiment, stored.experiment_id)
        assert stored.git_commit == experiment.build_sha == "1" * 40
        assert stored.attempt_count == (2 if resume else 1)
        cases = list(
            await session.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.experiment_run_id == run.id
                )
            )
        )
        assert len(cases) == 4
        if matches:
            assert len(driver.calls) == 4
            assert stored.status == "SUCCEEDED"
        else:
            assert not driver.calls
            assert stored.status == "FAILED"
            assert stored.failure_code == (
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION" if worker else "EXPERIMENT_BUILD_ID_UNKNOWN"
            )
            assert all(
                c.status == "FAILED" and c.failure_code == stored.failure_code for c in cases
            )
