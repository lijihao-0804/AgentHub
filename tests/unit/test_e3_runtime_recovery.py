from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.models import AgentRun, RunStep
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import drivers
from packages.evaluation.judge import JUDGE_MANIFEST_KEY, JUDGE_OBSERVATION_KEY
from packages.evaluation.metrics import evaluate_case
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)


@pytest.fixture
def execution(monkeypatch):
    run = EvaluationExperimentRun(
        id=uuid4(), workspace_id=uuid4(), dataset_version_id=uuid4(), split="DEV"
    )
    item = EvaluationDatasetItem(
        id=uuid4(),
        dataset_version_id=run.dataset_version_id,
        split="DEV",
        category="KNOWLEDGE_QA",
        input={"question": "question"},
        expected={"answer": "PRIVATE-ANSWER-317"},
    )
    variant = EvaluationExperimentVariant(
        id=uuid4(),
        agent_version_id=uuid4(),
        resolved_spec_hash="a" * 64,
        variant_hash="b" * 64,
        variant_metadata={},
        effective_wiki_publications=[],
        effective_knowledge_snapshots=[
            dict(
                knowledge_base_id="kb",
                snapshot_id="id",
                binding_mode="LATEST",
                snapshot_content_hash="hash",
            )
        ],
    )
    agent = AgentRun(
        id=uuid4(),
        workspace_id=run.workspace_id,
        agent_version_id=variant.agent_version_id,
        resolved_spec_hash=variant.resolved_spec_hash,
        status="SUCCEEDED",
        final_output="PRIVATE-ANSWER-317",
        completed_at=datetime.now(UTC),
        input_text="question",
        model_step_count=1,
        tool_call_count=0,
        total_input_tokens=10,
        total_output_tokens=5,
        total_tokens=15,
        total_cached_tokens=0,
        effective_wiki_publications=[],
        effective_knowledge_snapshots=[
            dict(knowledge_base_id="kb", snapshot_id="id", snapshot_hash="hash")
        ],
    )
    case = EvaluationExperimentCaseResult(
        id=uuid4(),
        agent_run_id=agent.id,
        experiment_variant_id=variant.id,
        dataset_item_id=item.id,
        experiment_run_id=run.id,
        workspace_id=run.workspace_id,
    )
    model = RunStep(
        kind="MODEL",
        status="SUCCEEDED",
        safe_metadata=dict(
            provider="fake",
            model="frozen",
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            cached_tokens=0,
        ),
    )
    finish = RunStep(kind="FINISH", status="SUCCEEDED", sequence_number=2, safe_metadata={})
    manifest = {}
    session = AsyncMock()
    session.scalar.side_effect = [
        variant,
        {"evaluator_manifest": manifest},
        SimpleNamespace(resolved_spec={}),
    ]
    session.scalars.side_effect = [[model], [finish], []]
    plan = SimpleNamespace(retry_policy=SimpleNamespace(max_attempts=1))
    monkeypatch.setattr(
        drivers, "parse_frozen_agent_spec", lambda *a, **kw: SimpleNamespace(model_plan=plan)
    )
    return dict(session=session, run=run, case=case, item=item, agent_run=agent), manifest


@pytest.mark.asyncio
async def test_durable_answer_and_model_receipts_without_live_calls(execution):
    args, _ = execution
    recovered = await drivers.recover_runtime_case(**args)
    observed = recovered.observation
    assert observed["answer_hash"] == canonical_json_hash("PRIVATE-ANSWER-317")
    assert "PRIVATE-ANSWER-317" not in str(observed)
    assert observed["trajectory_steps"][0]["kind"] == "FINISH"
    assert evaluate_case("KNOWLEDGE_QA", args["item"].expected, observed)["task_success"].value == 1
    assert recovered.model_attempts_complete and recovered.aggregate_billing_complete
    assert recovered.total_tokens == recovered.model_attempts[0]["total_tokens"] == 15
    assert recovered.latency_ms is None and "timing" not in observed


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [False, True])
async def test_lost_judge_and_historical_business_outcome_are_unknown(execution, profile):
    args, manifest = execution
    args["item"].expected.update(
        open_ended=not profile, business_postcondition={"action_keys": ["a"]}
    )
    manifest["evaluator_versions"] = {JUDGE_MANIFEST_KEY: "jv2-" + "a" * 16}
    if profile:
        manifest["profile_judge_v2"] = {"types": ["SEMANTIC_JUDGE"]}
    recovered = await drivers.recover_runtime_case(**args)
    for field in (JUDGE_OBSERVATION_KEY, "business_outcome", "judge_billing"):
        assert field in recovered.observation["recovery_missing_fields"]
        assert field not in recovered.observation
    assert recovered.model_attempts_complete
    assert not recovered.aggregate_billing_complete and not recovered.aggregate_tokens_complete


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
async def test_persisted_denial_is_distinct_from_action_execution(execution, late):
    args, _ = execution
    args["item"].category = "APPROVAL"
    args["item"].expected = {"decision": "DENIED"}
    approval = Approval(
        id=uuid4(),
        logical_action_id="action",
        tool_identity="ticket",
        decision_status="DENIED",
        execution_status="NOT_STARTED",
        updated_at=args["agent_run"].completed_at + timedelta(seconds=1 if late else -1),
    )
    args["session"].scalars.side_effect = [[], [], [approval]]
    recovered = await drivers.recover_runtime_case(**args)
    if late:
        assert "approval_decision" not in recovered.observation
        assert "action_executed" not in recovered.observation
        assert "approval_facts" in recovered.observation["recovery_missing_fields"]
        return
    assert recovered.observation["approval_decision"] == "DENIED"
    assert recovered.observation["action_executed"] is False
    assert not recovered.model_attempts_complete


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["model_step_count", "total_input_tokens", "total_tokens"])
async def test_partial_step_receipts_cannot_prove_aggregate_usage(execution, field):
    args, _ = execution
    setattr(args["agent_run"], field, 99)
    recovered = await drivers.recover_runtime_case(**args)
    assert not recovered.model_attempts_complete
    assert not recovered.aggregate_billing_complete


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["input_text", "resolved_spec_hash", "effective_knowledge_snapshots"]
)
async def test_wrong_execution_never_supplies_case_evidence(execution, field):
    args, _ = execution
    setattr(args["agent_run"], field, None)
    assert await drivers.recover_runtime_case(**args) is None
    args["session"].scalars.assert_not_awaited()
