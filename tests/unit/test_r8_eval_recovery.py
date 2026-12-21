from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import runner
from packages.evaluation.execution.contracts import CaseExecutionObservation


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["match", "unverified", "wrong_build"])
async def test_cancel_recovery_requires_verified_settlement(monkeypatch, scenario):
    run = SimpleNamespace(
        id=uuid4(), workspace_id=uuid4(), status="CANCEL_REQUESTED", lease_expires_at=None
    )
    case = SimpleNamespace(
        id=uuid4(),
        workspace_id=run.workspace_id,
        dataset_item_id=uuid4(),
        agent_run_id=uuid4(),
        status="RUNNING",
    )
    session = AsyncMock()
    session.scalars.side_effect = [[run], [case], []]
    session.scalar.side_effect = [
        1,
        SimpleNamespace(category="KNOWLEDGE_QA"),
        SimpleNamespace(status="SUCCEEDED"),
        uuid4(),
        None,
    ]
    session.execute.return_value = SimpleNamespace(rowcount=1)
    validate = AsyncMock()
    if scenario == "wrong_build":
        validate.side_effect = AgentHubError(
            "EXPERIMENT_REPRODUCIBILITY_VIOLATION", "wrong build", 409
        )
    monkeypatch.setattr(runner.ExperimentRunner, "_validate_execution_plan", validate)
    observation = CaseExecutionObservation(
        observation={"answer_hash": "digest", "observed_agent_status": "SUCCEEDED"},
        agent_run_id=case.agent_run_id,
        total_tokens=15,
    )
    project = AsyncMock(return_value=None if scenario == "unverified" else observation)
    monkeypatch.setattr(runner, "recover_runtime_case", project)
    await runner.reconcile_experiment_runs(
        lambda: nullcontext(session), queue=AsyncMock(), settings=Settings(testing=True)
    )
    validate.assert_awaited_once()
    session.commit.assert_awaited_once()
    assert run.status == "CANCELLED"
    if scenario == "match":
        assert session.execute.await_count == 2
        values = session.execute.await_args_list[0].args[0].compile().params
        assert values["total_tokens"] == 15
        assert values["observation"]["answer_hash"] == "digest"
        assert values["observation"]["cost_status"] == "PRICING_BINDING_MISSING"
    else:
        assert case.status == "FAILED"
        assert session.execute.await_count == 1
        if scenario == "wrong_build":
            project.assert_not_awaited()
