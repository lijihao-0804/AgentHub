"""Offline checks at the cancellation settlement and blind review boundaries."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import Response

from apps.api.routes import blind_reviews
from packages.agent_runtime.models import AgentRun, AgentVersion, RunStep
from packages.agent_runtime.publish import _resolved_spec
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.cancellation import close_approval_wait
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
    PricingSnapshot,
)
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from packages.evaluation.runner import ExperimentRunner
from tests.unit.test_agent_publish import _agent, _profile


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize(
    ("terminal", "execution", "late"),
    [
        ("CANCELLED", "NOT_STARTED", False),
        ("NEEDS_ATTENTION", "UNKNOWN_OUTCOME", False),
        ("CANCELLED", "SUCCEEDED", True),
        ("WAITING_APPROVAL", "NOT_STARTED", False),
        ("WAITING_APPROVAL", "CLAIMED", False),
        ("WAITING_APPROVAL", "UNKNOWN_OUTCOME", False),
    ],
)
async def test_cancelled_approval_uses_frozen_price_and_time_bound_facts(
    stale, terminal, execution, late
):
    now = datetime.now(UTC)
    agent = _agent(model_retry_policy={"max_attempts": 1})
    ws = agent.workspace_id
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=ws)
    spec = _resolved_spec(
        agent=agent, model=((profile,), {profile.id: "deepseek"}), bindings=(), tools=()
    )
    version = AgentVersion(id=uuid4(), workspace_id=ws, resolved_spec=spec)
    price = PricingSnapshot(
        id=uuid4(),
        workspace_id=ws,
        provider="deepseek",
        model=profile.model,
        currency="USD",
        input_price_per_1m=Decimal(1),
        output_price_per_1m=Decimal(2),
        effective_at=now,
        name="fixture",
        source_note="synthetic",
    )
    price.content_hash = pricing_snapshot_content_hash(price)
    run = EvaluationExperimentRun(
        id=uuid4(),
        created_by=uuid4(),
        workspace_id=ws,
        experiment_id=uuid4(),
        dataset_version_id=uuid4(),
        execution_policy_version_id=uuid4(),
        split="DEV",
        status="CANCEL_REQUESTED",
    )
    variant = EvaluationExperimentVariant(
        id=uuid4(),
        workspace_id=ws,
        experiment_id=run.experiment_id,
        agent_version_id=version.id,
        resolved_spec_hash=canonical_json_hash(spec),
        variant_hash="b" * 64,
        variant_metadata={},
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
        pricing_snapshot_id=price.id,
        pricing_snapshot_hash=price.content_hash,
    )
    item = EvaluationDatasetItem(
        id=uuid4(),
        dataset_version_id=run.dataset_version_id,
        split=run.split,
        category="APPROVAL",
        input={"request": "synthetic"},
        expected={"decision": "APPROVED"},
    )
    runtime = AgentRun(
        id=uuid4(),
        workspace_id=ws,
        agent_version_id=version.id,
        resolved_spec_hash=variant.resolved_spec_hash,
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
        input_text="synthetic",
        status=terminal,
        created_by=run.created_by,
        completed_at=None if terminal == "WAITING_APPROVAL" else now,
        model_step_count=1,
        tool_call_count=1,
        total_input_tokens=10,
        total_output_tokens=5,
        total_tokens=15,
        total_cached_tokens=0,
        total_cost_amount=Decimal(99),
        cost_currency="USD",
    )
    case = EvaluationExperimentCaseResult(
        id=uuid4(),
        workspace_id=ws,
        experiment_run_id=run.id,
        experiment_variant_id=variant.id,
        dataset_item_id=item.id,
        agent_run_id=runtime.id,
        status="RUNNING",
    )
    model = RunStep(
        kind="MODEL",
        status="SUCCEEDED",
        sequence_number=1,
        safe_metadata=dict(
            provider=price.provider,
            model=price.model,
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            cached_tokens=0,
        ),
    )
    wait = RunStep(kind="APPROVAL_WAIT", status="SUCCEEDED", sequence_number=2, safe_metadata={})
    approval = Approval(
        id=uuid4(),
        workspace_id=ws,
        run_id=runtime.id,
        requested_by=run.created_by,
        agent_version_id=version.id,
        decision_status="APPROVED",
        execution_status=execution,
        # The in-memory row does not receive the database's zero default.
        execution_attempt_count=0 if execution == "NOT_STARTED" else 1,
        updated_at=now + timedelta(seconds=1 if late else -1),
        logical_action_id="action-1",
        tool_identity="synthetic",
        canonical_args_hash="a" * 64,
    )
    waiting = terminal == "WAITING_APPROVAL"
    if waiting:
        runtime.resume_pending = True
        runtime.waiting_approval_id = approval.id
    session = AsyncMock()
    session.add = Mock()
    recovery = [variant, uuid4(), {"evaluator_manifest": {}}, version]
    evidence = [[model], [wait], [approval]]
    session.scalar.side_effect = [
        runtime,
        *recovery,
        *([uuid4(), None, *recovery] if waiting else []),
        variant.id,
        variant,
        version,
    ]
    session.scalars.side_effect = [
        *evidence,
        *([[approval], *evidence] if waiting else []),
        [price],
    ]
    session.execute.return_value = SimpleNamespace(rowcount=1)
    runner = ExperimentRunner(AsyncMock())
    # Build and variant verification have dedicated E1/E4 tests.
    runner._validate_execution_plan = AsyncMock()
    await runner._settle_cancelled_links(session, run, [(case, item)], stale=stale)
    runner._validate_execution_plan.assert_awaited_once_with(session, run_id=run.id)
    session.commit.assert_not_awaited()
    session.execute.assert_awaited_once()
    values = session.execute.await_args.args[0].compile().params
    if waiting:
        terminal = "CANCELLED" if execution == "NOT_STARTED" else "NEEDS_ATTENTION"
        assert runtime.status == terminal
        assert runtime.waiting_approval_id is None and runtime.resume_pending is False
        session.add.assert_called_once()
        assert approval.decision_status == "APPROVED" and approval.execution_status == execution
    assert values["observed_agent_status"] == terminal
    assert values["agent_run_id"] == runtime.id
    observation = values["observation"]
    if late:
        assert "approval_facts" not in observation
        assert "approval_facts" in observation["recovery_missing_fields"]
    else:
        assert observation["approval_decision"] == "APPROVED"
        assert observation["approval_facts"][0]["execution_status"] == execution
        assert observation["action_executed"] is False
    assert observation["cost_status"] == "KNOWN"
    assert values["cost_currency"] == "USD"
    session.execute.return_value = [
        (
            values["cost_amount"],
            values["cost_currency"],
            values["total_tokens"],
            observation["aggregate_tokens_complete"],
        )
    ]
    assert await runner._run_usage(session, run_id=run.id) == (Decimal("0.000020"), 15)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["binding", "requester", "pointer"])
async def test_cancel_does_not_take_over_an_unverified_wait(fault):
    run = EvaluationExperimentRun(
        id=uuid4(),
        workspace_id=uuid4(),
        created_by=uuid4(),
        execution_policy_version_id=uuid4(),
        status="CANCEL_REQUESTED",
    )
    agent = AgentRun(
        id=uuid4(),
        workspace_id=run.workspace_id,
        created_by=run.created_by,
        agent_version_id=uuid4(),
        status="WAITING_APPROVAL",
        resume_pending=True,
        waiting_approval_id=uuid4(),
    )
    approval = Approval(
        id=uuid4() if fault == "pointer" else agent.waiting_approval_id,
        run_id=agent.id,
        workspace_id=agent.workspace_id,
        requested_by=uuid4() if fault == "requester" else agent.created_by,
        agent_version_id=agent.agent_version_id,
        decision_status="PENDING",
    )
    session = AsyncMock()
    session.scalar.return_value = None if fault == "binding" else uuid4()
    session.scalars.return_value = [approval]
    case = EvaluationExperimentCaseResult(
        id=uuid4(),
        workspace_id=run.workspace_id,
        experiment_run_id=run.id,
        agent_run_id=agent.id,
        status="RUNNING",
    )
    assert not await close_approval_wait(session, run=run, case=case, agent_run=agent)
    assert agent.status == "WAITING_APPROVAL" and agent.resume_pending
    assert approval.decision_status == "PENDING"
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("already_voted", [False, True])
async def test_blind_routes_hide_scores_and_reject_packet_before_loading_cases(already_voted):
    actor, ws = uuid4(), uuid4()
    run = SimpleNamespace(id=uuid4(), split="DEV", purpose="DEVELOPMENT", status="SUCCEEDED")
    row = SimpleNamespace(
        status="REVIEWING",
        reviewer_a_id=actor if already_voted else uuid4(),
        reviewer_b_id=uuid4(),
        adjudicator_id=uuid4(),
        reviews={str(actor): {"private": True}} if already_voted else {},
        summary={"score": 99},
    )
    session = AsyncMock()
    session.scalar.side_effect = [run, row, run, row]
    response = Response()
    assert await blind_reviews.status(ws, run.id, actor, session, response) == {
        "status": "REVIEWING",
        "can_start": False,
        "can_vote": False,
        "review_count": int(already_voted),
        "summary": None,
    }
    assert response.headers["Cache-Control"] == "no-store"
    with pytest.raises(AgentHubError) as exc:
        await blind_reviews.packet(ws, run.id, actor, session, Response())
    assert exc.value.status_code == 403
    session.execute.assert_not_awaited()
    session.scalars.assert_not_awaited()
