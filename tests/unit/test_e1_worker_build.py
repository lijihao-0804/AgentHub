from contextlib import nullcontext
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.config.settings import Settings
from packages.evaluation.models import (
    EvaluationDatasetVersion,
    EvaluationExperiment,
    EvaluationExperimentRun,
)
from packages.evaluation.reproducibility import experiment_spec_hash
from packages.evaluation.runner import ExperimentRunner


@pytest.mark.asyncio
@pytest.mark.parametrize("generation", [1, 2])
@pytest.mark.parametrize(
    ("worker", "code"),
    [
        ("b" * 40, "EXPERIMENT_REPRODUCIBILITY_VIOLATION"),
        ("", "EXPERIMENT_BUILD_ID_UNKNOWN"),
        ("invalid", "EXPERIMENT_BUILD_ID_UNKNOWN"),
    ],
)
async def test_worker_rejects_before_recovery_or_dispatch(monkeypatch, generation, worker, code):
    frozen = "a" * 40
    spec = {"build_sha": frozen}
    experiment = EvaluationExperiment(
        status="READY", build_sha=frozen, spec_json=spec, spec_hash=experiment_spec_hash(spec)
    )
    run = EvaluationExperimentRun(
        id=uuid4(),
        status="RUNNING",
        lease_generation=generation,
        git_commit=frozen,
        experiment_spec_hash=experiment.spec_hash,
    )
    dataset = EvaluationDatasetVersion(status="PUBLISHED")
    session = AsyncMock()
    session.scalar.side_effect = [run, run, run, experiment, dataset]
    runner = ExperimentRunner(lambda: nullcontext(session))
    runner.prepare_run = AsyncMock()
    runner.claim_run = AsyncMock(return_value=True)
    runner.recover_inflight_cases = AsyncMock()
    runner._dispatch = AsyncMock()
    runner._fail_run = AsyncMock(return_value=True)
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", worker)

    await runner.execute(run_id=run.id, owner="worker", settings=Settings(testing=True))

    runner.recover_inflight_cases.assert_not_awaited()
    runner._dispatch.assert_not_awaited()
    runner._fail_run.assert_awaited_once()
    assert runner._fail_run.await_args.kwargs["failure_code"] == code
    assert experiment.build_sha == run.git_commit == frozen
