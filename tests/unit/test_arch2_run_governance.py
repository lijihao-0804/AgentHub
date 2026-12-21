"""The persisted evaluation identity must hold before and after dispatch."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import run_adapter
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.evaluation.policy import binding as policy

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("category", ["TOOL", "APPROVAL", "MULTI_STEP"])
async def test_unbound_formal_case_does_not_commit_orphan_run(category):
    workspace = uuid4()
    service = NS(prepare_run=AsyncMock())
    factory = AsyncMock(return_value=NS(workspace_id=str(workspace)))
    driver = AgentRuntimeEvaluationDriver(service, factory)
    with pytest.raises(AgentHubError) as error:
        await driver.prepare(
            run=NS(id=uuid4(), workspace_id=workspace, execution_policy_version_id=None),
            variant=NS(
                agent_version_id=uuid4(),
                effective_knowledge_snapshots=[],
                effective_wiki_publications=[],
            ),
            item=NS(category=category, input={"task": "test"}, expected={"decision": "DENIED"}),
        )
    assert error.value.code == "EVALUATION_POLICY_BINDING_REQUIRED"
    service.prepare_run.assert_not_awaited()


@pytest.mark.parametrize("fault", ["case", "policy", "experiment", "principal", None])
async def test_model_receipt_revalidates_dispatch_link(monkeypatch, fault):
    actor, run_id, case, experiment, version = [uuid4() for _ in range(5)]
    link = policy._CaseLink(case, experiment, version)
    binding = NS(
        id=uuid4(),
        origin="EVALUATION",
        policy_hash="frozen",
        environment_instance_id=None,
        lease_fence=1,
        case_result_id=uuid4() if fault == "case" else None,
        policy_version_id=uuid4() if fault == "policy" else version,
        experiment_run_id=uuid4() if fault == "experiment" else experiment,
        principal_id=uuid4() if fault == "principal" else actor,
    )
    monkeypatch.setattr(run_adapter, "load_binding", AsyncMock(return_value=binding))
    monkeypatch.setattr(run_adapter, "linked_experiment", AsyncMock(return_value=link))
    version_check = AsyncMock()
    monkeypatch.setattr(policy, "_validated_version", version_check)
    record_fact = AsyncMock()
    monkeypatch.setattr(
        run_adapter, "EvidenceService", Mock(return_value=NS(record_fact=record_fact))
    )
    workspace = uuid4()
    scope = policy.evidence_scope(
        binding, link, workspace_id=workspace, run_id=run_id, actor_id=actor
    )
    pending = run_adapter.RunGovernance().record_model_attempt(
        AsyncMock(),
        workspace_id=workspace,
        dispatch_scope=scope,
        run_id=run_id,
        actor_id=actor,
        sequence_number=4,
        kind="AUXILIARY_MODEL",
        status="SUCCEEDED",
        actor_role="AGENT",
        inference_origin="MOCK",
    )
    if fault:
        with pytest.raises(AgentHubError) as error:
            await pending
        assert error.value.code == "EVALUATION_BINDING_CORRUPT"
        record_fact.assert_not_awaited()
    else:
        await pending
        version_check.assert_awaited_once()
        assert record_fact.await_args.kwargs["case_result_id"] == case
        assert record_fact.await_args.kwargs["payload_safe_json"]["trial_key"] == str(case)
