"""Phase 2: runner auto-assesses evidence; gate require_verified consumes the latest assessment."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.evidence.models import EvaluationEvidenceAssessment
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import ExperimentRunner
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (  # noqa: F401
    TEST_DATABASE_URL,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_fixture,
)
from tests.integration.test_m7ef_ablation_release_gate import _CountingDriver, _release_run

db_factory = _db_factory_fixture
migrated_database = _migrated_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_auto_assessment_and_gate_require_verified(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"ic13-{uuid4().hex}")
        run, baseline, candidate, context = await _release_run(session, base)
    await ExperimentRunner(
        db_factory,
        driver=_CountingDriver(),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(run_id=run.id, owner="ic13", settings=Settings(testing=True))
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
        assert assessments, "runner must auto-create an evidence assessment"
        assessment = assessments[0]
        assert assessment.coverage["planned_trials"] >= 1
        # No MODEL_ATTEMPT evidence was recorded by the counting driver -> not VERIFIED.
        assert assessment.dimensions["evidence_integrity"] != "VERIFIED"

        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=context, run_id=run.id)
        comparison = await metrics.create_comparison(
            session, context=context, run_id=run.id,
            baseline_variant_id=baseline.id, candidate_variant_id=candidate.id,
        )
        gate = EvaluationReleaseGateService()
        policy = await gate.create_policy(
            session, context=context, name=f"rv-{uuid4().hex}", description=None,
            policy_json={
                "rules": [{"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}],
                "require_verified": True,
            },
        )
        decision = await gate.create_decision(
            session, context=context, run_id=run.id,
            comparison_id=comparison.id, policy_id=policy.id,
        )
        evidence_rules = [
            r for r in decision.rule_results if r.get("metric") == "evidence_verification"
        ]
        assert evidence_rules and evidence_rules[0]["status"] == "FAIL"
        assert evidence_rules[0]["reason"] == "evidence_not_verified"
        assert decision.evidence_assessment_id == assessment.id
        assert decision.status != "PASS"
