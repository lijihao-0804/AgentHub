"""Cancel after a real approval commit and before the driver can resume."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import ApprovalService
from packages.approvals.models import Approval
from packages.control_plane.rbac import APPROVE_ACTION
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.execution_context.dispatch import DispatchFence, bind_dispatch_fence
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperimentCaseResult, EvaluationExperimentRun
from packages.evaluation.runner import ExperimentRunner, reconcile_experiment_runs
from tests.integration import test_m7c_experiment_runner as base

db_factory = base.db_factory
migrated_database = base.migrated_database
pytestmark = base.pytestmark


async def _experiment(session, build):
    seed = await base._seed(session, label=uuid4().hex)
    context = base._manager_context(seed)
    version = seed["version"]
    spec = version.resolved_spec
    version.resolved_spec = {
        **spec,
        "model": {**spec["model"], "retry_policy": {"max_attempts": 1}},
    }
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    await session.commit()
    item = {
        **base._item("approval", split="DEV", ordinal=0),
        "category": "APPROVAL",
        "input": {"action": "synthetic"},
        "expected": {"decision": "APPROVED"},
    }
    _, dataset = await base._published_version(session, seed, items=[item])
    price = await base._pricing(session, seed)
    service = ExperimentService(build)
    experiment = await service.create_experiment(
        session,
        context=context,
        name=uuid4().hex,
        description=None,
        dataset_version_id=dataset.id,
        split="DEV",
        purpose="DEVELOPMENT",
    )
    await service.add_variant(
        session,
        context=context,
        experiment_id=experiment.id,
        label="synthetic",
        agent_version_id=version.id,
        pricing_snapshot_id=price.id,
        ordinal=0,
    )
    await service.finalize_experiment(session, context=context, experiment_id=experiment.id)
    run, _ = await service.create_run(session, context=context, experiment_id=experiment.id)
    return run.id, context


class _WaitingRuntime(AgentRunService):
    """Inject just the persisted model receipt and interrupt, without any provider."""

    async def execute_prepared_run(self, context, *, run_id):
        async with self.session_factory() as session:
            run = await session.get(AgentRun, run_id)
            run.status = "WAITING_APPROVAL"
            run.waiting_approval_id = uuid4()
            run.model_step_count = 1
            run.total_input_tokens, run.total_output_tokens = 10, 5
            run.total_tokens, run.total_cached_tokens = 15, 0
            run.total_cost_amount, run.cost_currency = Decimal("99"), "USD"
            session.add(
                Approval(
                    id=run.waiting_approval_id,
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    requested_by=run.created_by,
                    agent_version_id=run.agent_version_id,
                    logical_action_id=uuid4().hex,
                    idempotency_key=uuid4().hex,
                    tool_identity="synthetic",
                    canonical_arguments={},
                    canonical_args_hash=canonical_json_hash({}),
                )
            )
            session.add(
                RunStep(
                    workspace_id=run.workspace_id,
                    agent_run_id=run.id,
                    sequence_number=2,
                    kind="MODEL",
                    status="SUCCEEDED",
                    safe_metadata=dict(
                        provider="fake",
                        model="frozen-model-a",
                        input_tokens=10,
                        output_tokens=5,
                        total_tokens=15,
                        cached_tokens=0,
                    ),
                )
            )
            session.add(
                RunStep(
                    workspace_id=run.workspace_id,
                    agent_run_id=run.id,
                    sequence_number=3,
                    kind="APPROVAL_WAIT",
                    status="SUCCEEDED",
                )
            )
            await session.commit()
        return SimpleNamespace(status="WAITING_APPROVAL", run_id=run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_approval_decided_then_cancelled_before_resume(db_factory, expired):
    build = StaticBuildIdentityProvider("1" * 40)
    async with db_factory() as session:
        run_id, context = await _experiment(session, build)
    stopped = asyncio.Event()

    class CancelAfterDecision(ApprovalService):
        async def decide(self, *args, **kwargs):
            result = await super().decide(*args, **kwargs)
            async with db_factory() as session:
                assert await runner.cancel(session, run_id=run_id)
                assert not await runner.cancel(session, run_id=run_id)
            stopped.set()
            return result

    runtime = _WaitingRuntime(
        db_factory,
        approval_service=CancelAfterDecision(db_factory, approval_evidence=ApprovalEvidence()),
        **run_policies(),
    )
    runtime.resume = AsyncMock()
    actor = context.model_copy(update={"permissions": context.permissions | {APPROVE_ACTION}})
    driver = AgentRuntimeEvaluationDriver(
        runtime,
        AsyncMock(return_value=context),
        approval_context_factory=AsyncMock(return_value=actor),
    )
    runner = ExperimentRunner(db_factory, driver=driver, build_identity_provider=build)
    async with db_factory() as session:
        await runner.prepare_run(session, run_id=run_id)
        assert await runner.claim_run(session, run_id=run_id, owner="live", lease_seconds=120)
        run = await session.get(EvaluationExperimentRun, run_id, populate_existing=True)
        fence = dict(run_id=run.id, owner="live", generation=run.lease_generation)
        case = await runner.claim_case(session, **fence)
    with bind_dispatch_fence(DispatchFence(AsyncMock(return_value=True), stopped, None)):
        with pytest.raises(asyncio.CancelledError):
            await runner._drive_case(run, case, stopped)
    runtime.resume.assert_not_awaited()
    async with db_factory() as session:
        linked = await session.get(EvaluationExperimentCaseResult, case.id)
        agent_id = linked.agent_run_id
        assert (await session.get(AgentRun, agent_id)).resume_pending
        if expired:
            parent = await session.get(EvaluationExperimentRun, run_id)
            parent.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        else:
            assert await runner._finish_run(session, **fence)

    queue = AsyncMock()
    for _ in range(2):
        requeued = await reconcile_experiment_runs(
            db_factory, queue=queue, settings=Settings(testing=True), build_identity_provider=build
        )
        assert run_id not in requeued
        async with db_factory() as session:
            assert not await runner.cancel(session, run_id=run_id)
            parent = await session.get(EvaluationExperimentRun, run_id)
            row = await session.get(EvaluationExperimentCaseResult, case.id)
            agent = await session.get(AgentRun, agent_id)
            assert parent.status == agent.status == row.observed_agent_status == "CANCELLED"
            assert agent.waiting_approval_id is None and not agent.resume_pending
            assert row.status == "SUCCEEDED" and row.agent_run_id == agent_id
            facts = row.observation["approval_facts"]
            assert len(facts) == 1 and facts[0]["decision_status"] == "APPROVED"
            assert facts[0]["execution_status"] == "NOT_STARTED"
            approval = await session.scalar(select(Approval).where(Approval.run_id == agent_id))
            assert facts[0]["approval_id"] == str(approval.id)
            assert approval.decision_source == "HUMAN" and approval.execution_attempt_count == 0
            assert approval.dispatch_started_at is None
            assert len(row.observation["model_attempts"]) == 1
            assert row.observation["model_attempts"][0]["total_tokens"] == 15
            assert row.observation["cost_status"] == "KNOWN" and row.cost_currency == "USD"
            assert await runner._run_usage(session, run_id=run_id) == (Decimal("0.000002"), 15)
            record = (
                await session.scalars(
                    select(EvaluationEvidenceRecord).where(
                        EvaluationEvidenceRecord.experiment_run_id == run_id,
                        EvaluationEvidenceRecord.kind == "APPROVAL_FACT",
                    )
                )
            ).one()
            assert record.agent_run_id == agent_id and record.case_result_id == case.id
            assert record.payload_safe_json["decision"] == "APPROVED"
