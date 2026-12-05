"""IC-17: activation rejects unbound policy or missing evidence assessment."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import Agent
from packages.agent_runtime.release import AgentReleaseService
from packages.agent_runtime.runtime import AgentRunService
from packages.control_plane.rbac import WORKSPACE_ADMIN
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationReleaseGateDecision
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import AgentRuntimeEvaluationDriver, ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService, get_template
from packages.model_gateway.contracts import ModelResponse, ModelUsage
from tests.integration.test_m4c_agent_runtime import ScriptedGateway, _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)
from tests.integration.test_m7b_experiments import _manager_context
from tests.integration.test_m7ef_ablation_release_gate import _release_run

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_RESPONSE = ModelResponse(
    content="answer-holdout",
    provider="fake",
    model="frozen-model-a",
    usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15, cached_tokens=0),
)


async def _prepare(db_factory, base):
    async with db_factory() as session:
        profile_service = EvaluationProfileService(session)
        profile = await profile_service.create_draft(
            workspace_id=base["workspace_id"],
            created_by=base["user"].id,
            name=f"neg-{uuid4().hex}",
            config=get_template("FACT_QA"),
        )
        await profile_service.publish(workspace_id=base["workspace_id"], version_id=profile.id)
        run, baseline, candidate, ctx = await _release_run(
            session, base, category="KNOWLEDGE_QA", profile_version_id=profile.id
        )

    async def context_factory(_run):
        return _manager_context(base)

    driver = AgentRuntimeEvaluationDriver(
        AgentRunService(
            db_factory,
            model_gateway_factory=lambda _s: ScriptedGateway([_RESPONSE] * 6),
        ),
        context_factory,
    )
    await ExperimentRunner(db_factory, driver=driver).execute(
        run_id=run.id, owner="neg", settings=Settings(testing=True)
    )
    async with db_factory() as session:
        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=ctx, run_id=run.id)
        comparison = await metrics.create_comparison(
            session,
            context=ctx,
            run_id=run.id,
            baseline_variant_id=baseline.id,
            candidate_variant_id=candidate.id,
        )
        gate = EvaluationReleaseGateService()
        policy = await gate.create_policy(
            session,
            context=ctx,
            name=f"neg-{uuid4().hex}",
            description=None,
            policy_json={
                "rules": [{"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}],
                "require_verified": True,
            },
        )
        decision = await gate.create_decision(
            session,
            context=ctx,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy.id,
        )
        assert decision.status == "PASS"
        agent = await session.scalar(
            select(Agent).where(
                Agent.workspace_id == base["workspace_id"], Agent.id == base["version"].agent_id
            )
        )
        agent.active_version_id = baseline.agent_version_id
        agent.release_gate_policy_id = policy.id
        await session.commit()
    return run, baseline, candidate, decision, agent, ctx


async def test_activation_requires_policy_binding(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"negpol-{uuid4().hex}")
    run, baseline, candidate, decision, agent, ctx = await _prepare(db_factory, base)
    manager = ctx.model_copy(update={"permissions": ctx.permissions | {WORKSPACE_ADMIN}})
    async with db_factory() as session:
        db_run = await session.get(type(run), run.id)
        db_run.execution_policy_version_id = None
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await AgentReleaseService().activate(
                session,
                manager,
                agent.id,
                operation_id=uuid4(),
                expected_active_version_id=baseline.agent_version_id,
                candidate_version_id=candidate.agent_version_id,
                run_id=run.id,
                comparison_id=decision.comparison_id,
                reason="negative",
            )
    assert exc.value.code == "AGENT_RELEASE_POLICY_BINDING_REQUIRED"


async def test_activation_requires_evidence_assessment(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"negev-{uuid4().hex}")
    run, baseline, candidate, decision, agent, ctx = await _prepare(db_factory, base)
    manager = ctx.model_copy(update={"permissions": ctx.permissions | {WORKSPACE_ADMIN}})
    async with db_factory() as session:
        db_decision = await session.get(EvaluationReleaseGateDecision, decision.id)
        db_decision.evidence_assessment_id = None
        db_decision.evidence_assessment_hash = None
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await AgentReleaseService().activate(
                session,
                manager,
                agent.id,
                operation_id=uuid4(),
                expected_active_version_id=baseline.agent_version_id,
                candidate_version_id=candidate.agent_version_id,
                run_id=run.id,
                comparison_id=decision.comparison_id,
                reason="negative",
            )
    assert exc.value.code == "AGENT_RELEASE_EVIDENCE_ASSESSMENT_REQUIRED"
