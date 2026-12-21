"""IC-17: activation rejects unbound policy or missing evidence assessment."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.models import Agent
from packages.agent_runtime.release import AgentReleaseService
from packages.agent_runtime.runtime import AgentRunService
from packages.control_plane.rbac import WORKSPACE_ADMIN
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.evidence.models import EvaluationEvidenceAssessment
from packages.evaluation.evidence.service import EvidenceService
from packages.evaluation.evidence.verifier import VERIFIER_VERSION
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationReleaseGateDecision, PricingSnapshot
from packages.evaluation.release_adapter import ReleaseQualification
from packages.evaluation.release_gate import EvaluationReleaseGateService, _decision_hash_payload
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
            **run_policies(),
        ),
        context_factory,
    )
    await ExperimentRunner(
        db_factory, driver=driver, build_identity_provider=StaticBuildIdentityProvider("e" * 40)
    ).execute(run_id=run.id, owner="neg", settings=Settings(testing=True))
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
            await AgentReleaseService(release_qualification=ReleaseQualification()).activate(
                session,
                manager,
                agent.id,
                operation_id=uuid4(),
                expected_active_version_id=baseline.agent_version_id,
                candidate_version_id=candidate.agent_version_id,
                run_id=run.id,
                comparison_id=decision.comparison_id,
                decision_id=decision.id,
                reason="negative",
            )
    assert exc.value.code == "AGENT_RELEASE_POLICY_BINDING_REQUIRED"


@pytest.mark.parametrize(
    ("fault", "error_code"),
    [
        ("missing", "AGENT_RELEASE_EVIDENCE_STALE"),
        ("superseded", "AGENT_RELEASE_EVIDENCE_STALE"),
        ("facts_changed", "AGENT_RELEASE_EVIDENCE_STALE"),
        ("hash_mismatch", "AGENT_RELEASE_EVIDENCE_INTEGRITY"),
        ("old_verifier", "AGENT_RELEASE_EVIDENCE_METHOD_UNSUPPORTED"),
    ],
)
async def test_activation_requires_current_intact_assessment(db_factory, fault, error_code) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"negev-{uuid4().hex}")
    run, baseline, candidate, decision, agent, ctx = await _prepare(db_factory, base)
    manager = ctx.model_copy(update={"permissions": ctx.permissions | {WORKSPACE_ADMIN}})
    async with db_factory() as session:
        assessment = await session.get(
            EvaluationEvidenceAssessment, decision.evidence_assessment_id
        )
        assert assessment is not None
        if fault == "missing":
            await session.delete(assessment)
        elif fault == "superseded":
            await EvidenceService(session).assess_run(
                workspace_id=run.workspace_id,
                experiment_run_id=run.id,
                verifier_version=VERIFIER_VERSION,
                planned=assessment.coverage["planned_trials"],
            )
        elif fault == "facts_changed":
            await EvidenceService(session).record_fact(
                workspace_id=run.workspace_id,
                experiment_run_id=run.id,
                kind="MODEL_ATTEMPT",
                payload_safe_json={"status": "UNKNOWN"},
                dedup_key=f"stale-assessment:{run.id}",
            )
        elif fault == "old_verifier":
            assessment.verifier_version = "retired-verifier"
        else:
            assessment.coverage = {**assessment.coverage, "verified_trials": 0}
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await AgentReleaseService(release_qualification=ReleaseQualification()).activate(
                session,
                manager,
                agent.id,
                operation_id=uuid4(),
                expected_active_version_id=baseline.agent_version_id,
                candidate_version_id=candidate.agent_version_id,
                run_id=run.id,
                comparison_id=decision.comparison_id,
                decision_id=decision.id,
                reason="negative",
            )
    assert exc.value.code == error_code


async def test_legacy_gate_pass_remains_readable_but_cannot_activate(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"legacy-pass-{uuid4().hex}")
    run, baseline, candidate, decision, agent, context = await _prepare(db_factory, base)
    async with db_factory() as session:
        historical = await session.get(EvaluationReleaseGateDecision, decision.id)
        historical.method_version = "release_gate_v2"
        historical.decision_hash = _decision_hash_payload(
            comparison_hash=historical.comparison_hash,
            policy_hash=historical.policy_hash,
            status=historical.status,
            rule_results=historical.rule_results,
            reasons=historical.reasons,
            method_version=historical.method_version,
        )
        await session.commit()
        read = await EvaluationReleaseGateService().get_decision(
            session,
            context=context,
            run_id=run.id,
            comparison_id=decision.comparison_id,
            policy_id=decision.policy_id,
        )
        assert read.status == "PASS"
        with pytest.raises(AgentHubError) as blocked:
            await AgentReleaseService(release_qualification=ReleaseQualification()).activate(
                session,
                context,
                agent.id,
                operation_id=uuid4(),
                expected_active_version_id=baseline.agent_version_id,
                candidate_version_id=candidate.agent_version_id,
                run_id=run.id,
                comparison_id=decision.comparison_id,
                decision_id=decision.id,
                reason="Historical gate method.",
            )
    assert blocked.value.code == "AGENT_RELEASE_GATE_METHOD_UNSUPPORTED"


@pytest.mark.parametrize(
    ("fault", "error_code"),
    [
        ("build", "EVALUATION_EXPERIMENT_INTEGRITY_ERROR"),
        ("currency", "EVALUATION_PRICING_INTEGRITY_ERROR"),
    ],
)
async def test_activation_rechecks_frozen_build_and_currency(db_factory, fault, error_code):
    async with db_factory() as session:
        base = await _seed(session, label=f"negfreeze-{uuid4().hex}")
    run, baseline, candidate, decision, agent, ctx = await _prepare(db_factory, base)
    manager = ctx.model_copy(update={"permissions": ctx.permissions | {WORKSPACE_ADMIN}})
    async with db_factory() as session:
        if fault == "build":
            stored_run = await session.get(type(run), run.id)
            stored_run.git_commit = "f" * 40
        else:
            pricing = await session.get(PricingSnapshot, candidate.pricing_snapshot_id)
            pricing.currency = "CNY" if pricing.currency != "CNY" else "USD"
        await session.flush()
        with pytest.raises(AgentHubError) as exc:
            await AgentReleaseService(release_qualification=ReleaseQualification()).activate(
                session,
                manager,
                agent.id,
                operation_id=uuid4(),
                expected_active_version_id=baseline.agent_version_id,
                candidate_version_id=candidate.agent_version_id,
                run_id=run.id,
                comparison_id=decision.comparison_id,
                decision_id=decision.id,
                reason="Reject a change to the frozen experiment.",
            )
        assert exc.value.code == error_code
        assert session.in_transaction()
        assert (await session.get(Agent, agent.id)).active_version_id == baseline.agent_version_id
