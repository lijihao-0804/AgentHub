"""Phase 4: Research-QA formal E2E (Runtime -> evidence -> profile -> comparison -> gate)."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.run_policies import run_policies
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.evidence.models import EvaluationEvidenceAssessment
from packages.evaluation.metrics_service import EvaluationMetricsService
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


async def test_research_qa_formal_e2e(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"p4r-{uuid4().hex}")
        profile_service = EvaluationProfileService(session)
        profile = await profile_service.create_draft(
            workspace_id=base["workspace_id"],
            created_by=base["user"].id,
            name=f"fact-{uuid4().hex}",
            config=get_template("FACT_QA"),
        )
        await profile_service.publish(workspace_id=base["workspace_id"], version_id=profile.id)
        run, baseline, candidate, _ctx = await _release_run(
            session, base, category="KNOWLEDGE_QA", profile_version_id=profile.id
        )

    async def context_factory(_run):
        return _manager_context(base)

    driver = AgentRuntimeEvaluationDriver(
        AgentRunService(
            db_factory,
            model_gateway_factory=lambda _session: ScriptedGateway(
                [_RESPONSE, _RESPONSE, _RESPONSE, _RESPONSE]
            ),
            **run_policies(),
        ),
        context_factory,
    )
    await ExperimentRunner(
        db_factory, driver=driver, build_identity_provider=StaticBuildIdentityProvider("e" * 40)
    ).execute(run_id=run.id, owner="p4r", settings=Settings(testing=True))

    async with db_factory() as session:
        assessments = list(
            await session.scalars(
                select(EvaluationEvidenceAssessment)
                .where(
                    EvaluationEvidenceAssessment.workspace_id == base["workspace_id"],
                    EvaluationEvidenceAssessment.experiment_run_id == run.id,
                )
                .order_by(EvaluationEvidenceAssessment.revision.desc())
            )
        )
        assert assessments
        assessment = assessments[0]
        assert assessment.dimensions["evidence_integrity"] == "VERIFIED"
        assert assessment.coverage["planned_trials"] >= 2

        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=_ctx, run_id=run.id)
        comparison = await metrics.create_comparison(
            session,
            context=_ctx,
            run_id=run.id,
            baseline_variant_id=baseline.id,
            candidate_variant_id=candidate.id,
        )
        assert "profile_task_success_rate" in comparison.metrics

        gate = EvaluationReleaseGateService()
        policy = await gate.create_policy(
            session,
            context=_ctx,
            name=f"p4r-pol-{uuid4().hex}",
            description=None,
            policy_json={
                "rules": [{"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}],
                "require_verified": True,
            },
        )
        decision = await gate.create_decision(
            session,
            context=_ctx,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy.id,
        )
        assert decision.status == "PASS"
        evidence_rule = next(
            r for r in decision.rule_results if r.get("metric") == "evidence_verification"
        )
        assert evidence_rule["status"] == "PASS"
        assert decision.evidence_assessment_id == assessment.id
