"""V2-5b integration: REGATE creates a superseding decision without overwriting history."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.config.settings import Settings
from packages.evaluation.evidence import EvidenceService
from packages.evaluation.evidence.verifier import VERIFIER_VERSION
from packages.evaluation.history import ScoringRunService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.release_gate import (
    RELEASE_GATE_METHOD_VERSION,
    EvaluationReleaseGateService,
)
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

_RULE = {"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}


async def test_regate_supersedes_without_overwrite(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v25b-{uuid4().hex}")
        run, baseline, candidate, context = await _release_run(session, base)
    await ExperimentRunner(db_factory, driver=_CountingDriver()).execute(
        run_id=run.id, owner="v25b", settings=Settings(testing=True)
    )
    async with db_factory() as session:
        metrics = EvaluationMetricsService()
        await metrics.materialize_metrics(session, context=context, run_id=run.id)
        comparison = await metrics.create_comparison(
            session,
            context=context,
            run_id=run.id,
            baseline_variant_id=baseline.id,
            candidate_variant_id=candidate.id,
        )
        gate = EvaluationReleaseGateService()
        policy1 = await gate.create_policy(
            session,
            context=context,
            name=f"p1-{uuid4().hex}",
            description=None,
            policy_json={"rules": [_RULE]},
        )
        first = await gate.create_decision(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy1.id,
        )
        policy2 = await gate.create_policy(
            session,
            context=context,
            name=f"p2-{uuid4().hex}",
            description=None,
            policy_json={"rules": [{"metric": "task_success", "rule": "NO_REGRESSION"}]},
        )
        second = await gate.regate(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy2.id,
            supersedes_decision_id=first.id,
            evidence_assessment_hash="a" * 64,
        )
        assert second.id != first.id
        assert second.supersedes_decision_id == first.id
        assert second.method_version == RELEASE_GATE_METHOD_VERSION
        # Historical decision unchanged.
        assert first.supersedes_decision_id is None
        again = await gate.regate(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy2.id,
            supersedes_decision_id=first.id,
            evidence_assessment_hash="a" * 64,
        )
        assert again.id == second.id  # idempotent

        # A different lineage for the same policy/method must NOT mutate history: conflict.
        policy3 = await gate.create_policy(
            session,
            context=context,
            name=f"p3-{uuid4().hex}",
            description=None,
            policy_json={"rules": [_RULE]},
        )
        third = await gate.create_decision(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy3.id,
        )
        from packages.core.errors.exceptions import AgentHubError

        with pytest.raises(AgentHubError) as exc:
            await gate.regate(
                session,
                context=context,
                run_id=run.id,
                comparison_id=comparison.id,
                policy_id=policy2.id,
                supersedes_decision_id=third.id,
                evidence_assessment_hash="b" * 64,
            )
        assert exc.value.code == "EVALUATION_REGATE_IDENTITY_CONFLICT"
        assert second.supersedes_decision_id == first.id  # history unchanged

        # IC-06: REGATE loads actual COMPLETED scoring + VERIFIED evidence and binds them.
        scoring_service = ScoringRunService(session)
        scoring = await scoring_service.create_rescore(
            workspace_id=run.workspace_id,
            source_experiment_run_id=run.id,
            method_version="scoring-v1",
            created_by=run.created_by,
            evidence_snapshot_hash="s" * 64,
        )
        scoring.state = "COMPLETED"
        scoring.metrics_snapshot = {
            "case_count": 2,
            "task_success_rate": 0.8,
            "per_variant": {
                str(baseline.id): {"case_count": 1, "task_success_rate": 1.0},
                str(candidate.id): {"case_count": 1, "task_success_rate": 0.6},
            },
        }
        evidence = EvidenceService(session)
        await evidence.record_fact(
            workspace_id=run.workspace_id,
            experiment_run_id=run.id,
            kind="MODEL_ATTEMPT",
            payload_safe_json={"actor_role": "AGENT", "inference_origin": "REAL_REMOTE"},
            dedup_key=f"ic06-{uuid4().hex}",
        )
        assessment = await evidence.assess_run(
            workspace_id=run.workspace_id,
            experiment_run_id=run.id,
            verifier_version=VERIFIER_VERSION,
        )
        await session.flush()
        policy4 = await gate.create_policy(
            session,
            context=context,
            name=f"p4-{uuid4().hex}",
            description=None,
            policy_json={"rules": [_RULE]},
        )
        decision4 = await gate.regate(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy4.id,
            supersedes_decision_id=second.id,
            scoring_run_id=scoring.id,
            evidence_assessment_id=assessment.id,
        )
        assert decision4.scoring_run_id == scoring.id
        assert decision4.evidence_assessment_hash == assessment.assessment_hash
        # The NEW scoring result (candidate 0.6 vs baseline 1.0) must drive the recompute.
        assert decision4.status == "FAIL"

        policy5 = await gate.create_policy(
            session,
            context=context,
            name=f"p5-{uuid4().hex}",
            description=None,
            policy_json={
                "rules": [
                    {
                        "metric": "profile_quality_score_mean",
                        "rule": "MIN_VALUE",
                        "threshold": 0.9,
                        "required": True,
                    },
                ]
            },
        )
        decision5 = await gate.regate(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy5.id,
            supersedes_decision_id=decision4.id,
            scoring_run_id=scoring.id,
            evidence_assessment_id=assessment.id,
        )
        assert decision5.status == "INCONCLUSIVE"
        assert "profile_quality_score_mean:INCONCLUSIVE" in decision5.reasons
        assert decision5.evidence_assessment_id == assessment.id

        policy6 = await gate.create_policy(
            session, context=context, name=f"p6-{uuid4().hex}", description=None,
            policy_json={
                "rules": [
                    {
                        "metric": "success_rate_delta",
                        "rule": "MIN_CI_LOWER_BOUND",
                        "threshold": 0.0,
                        "required": True,
                    }
                ]
            },
        )
        decision6 = await gate.regate(
            session, context=context, run_id=run.id, comparison_id=comparison.id,
            policy_id=policy6.id, supersedes_decision_id=decision5.id,
            scoring_run_id=scoring.id, evidence_assessment_id=assessment.id,
        )
        assert decision6.status == "INCONCLUSIVE"
        assert "success_rate_delta:INCONCLUSIVE" in decision6.reasons

        pending = await scoring_service.create_rescore(
            workspace_id=run.workspace_id,
            source_experiment_run_id=run.id,
            method_version="scoring-v2",
            created_by=run.created_by,
            evidence_snapshot_hash="s" * 64,
        )
        with pytest.raises(AgentHubError) as exc2:
            await gate.regate(
                session,
                context=context,
                run_id=run.id,
                comparison_id=comparison.id,
                policy_id=policy4.id,
                supersedes_decision_id=second.id,
                scoring_run_id=pending.id,
            )
        assert exc2.value.code == "EVALUATION_SCORING_RUN_NOT_COMPLETED"
