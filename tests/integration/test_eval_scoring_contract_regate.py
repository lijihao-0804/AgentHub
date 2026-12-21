"""Real-PG round trip from ScoringRunService output into REGATE statistics."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.evidence import EvidenceService
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.evidence.verifier import VERIFIER_VERSION
from packages.evaluation.history import ScoringRunService
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
)
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService
from packages.evaluation.scoring.contracts import (
    PER_TRIAL_SCORE_SCHEMA_VERSION,
    SCORING_SNAPSHOT_SCHEMA_VERSION,
    TRIAL_SNAPSHOT_SCHEMA_VERSION,
)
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


async def _evidence_hash(session, workspace_id, run_id):
    rows = list(
        await session.scalars(
            select(EvaluationEvidenceRecord).where(
                EvaluationEvidenceRecord.workspace_id == workspace_id,
                EvaluationEvidenceRecord.experiment_run_id == run_id,
            )
        )
    )
    return canonical_json_hash(
        sorted(
            (
                {"id": str(row.id), "kind": row.kind, "payload_hash": row.payload_hash}
                for row in rows
            ),
            key=lambda entry: entry["id"],
        )
    )


async def test_real_scoring_snapshot_drives_regate(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"score-contract-{uuid4().hex}")
        profiles = EvaluationProfileService(session)
        profile = await profiles.create_draft(
            workspace_id=base["workspace_id"],
            created_by=base["user"].id,
            name=f"regret-{uuid4().hex}",
            config={
                "scorers": [
                    {
                        "id": "evidence",
                        "type": "RETRIEVAL_RANKING",
                        "version": "v1",
                        "role": "REQUIRED",
                        "min_score": 0.8,
                    }
                ],
                "quality_weights": {},
            },
            evidence_requirements={"required_kinds": ["MODEL_ATTEMPT"]},
        )
        await profiles.publish(workspace_id=base["workspace_id"], version_id=profile.id)
        run, baseline, candidate, context = await _release_run(
            session,
            base,
            case_keys=("scoring-contract",),
            profile_version_id=profile.id,
            category="RETRIEVAL",
        )

    await ExperimentRunner(
        db_factory,
        driver=_CountingDriver(),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(
        run_id=run.id,
        owner="scoring-contract",
        settings=Settings(testing=True),
    )

    async with db_factory() as session:
        case_rows = (
            await session.execute(
                select(EvaluationExperimentCaseResult, EvaluationDatasetItem)
                .join(
                    EvaluationDatasetItem,
                    (
                        EvaluationDatasetItem.workspace_id
                        == EvaluationExperimentCaseResult.workspace_id
                    )
                    & (
                        EvaluationDatasetItem.id
                        == EvaluationExperimentCaseResult.dataset_item_id
                    ),
                )
                .where(
                    EvaluationExperimentCaseResult.workspace_id == run.workspace_id,
                    EvaluationExperimentCaseResult.experiment_run_id == run.id,
                )
            )
        ).all()
        for case, _item in case_rows:
            if case.experiment_variant_id == candidate.id:
                case.observation = {
                    **case.observation,
                    "final_chunk_ids": [],
                }

        evidence = EvidenceService(session)
        for case, _item in case_rows:
            await evidence.record_fact(
                workspace_id=run.workspace_id,
                experiment_run_id=run.id,
                case_result_id=case.id,
                kind="MODEL_ATTEMPT",
                payload_safe_json={
                    "actor_role": "AGENT",
                    "inference_origin": "REAL_REMOTE",
                    "status": "SUCCEEDED",
                    "trial_key": str(case.id),
                },
                dedup_key=f"scoring-contract:{case.id}",
                source_service="test.evaluation",
            )
        await session.flush()
        evidence_snapshot_hash = await _evidence_hash(session, run.workspace_id, run.id)

        live_profile = await session.get(type(profile), profile.id)
        assert live_profile is not None
        scoring_service = ScoringRunService(session)
        scoring = await scoring_service.create_rescore(
            workspace_id=run.workspace_id,
            source_experiment_run_id=run.id,
            method_version="profile-v1",
            created_by=run.created_by,
            evidence_snapshot_hash=evidence_snapshot_hash,
            profile_version_id=live_profile.id,
            profile_hash=live_profile.profile_hash,
        )
        scoring = await scoring_service.execute_rescore(
            workspace_id=run.workspace_id,
            scoring_run_id=scoring.id,
        )
        assert scoring.metrics_snapshot["schema_version"] == SCORING_SNAPSHOT_SCHEMA_VERSION
        trial_snapshot = scoring.metrics_snapshot["trial_snapshot"]
        assert trial_snapshot["schema_version"] == TRIAL_SNAPSHOT_SCHEMA_VERSION
        assert len(trial_snapshot["trials"]) == len(case_rows)
        assert all(
            trial["schema_version"] == PER_TRIAL_SCORE_SCHEMA_VERSION
            for trial in trial_snapshot["trials"]
        )
        candidate_trial = next(
            trial
            for trial in trial_snapshot["trials"]
            if trial["variant_id"] == str(candidate.id)
        )
        baseline_trial = next(
            trial
            for trial in trial_snapshot["trials"]
            if trial["variant_id"] == str(baseline.id)
        )
        assert candidate_trial["task_success"] == "FAIL"
        assert baseline_trial["task_success"] == "PASS"
        assert candidate_trial["scorers"][0]["scorer_id"] == "evidence"

        assessment = await evidence.assess_run(
            workspace_id=run.workspace_id,
            experiment_run_id=run.id,
            verifier_version=VERIFIER_VERSION,
        )
        assert assessment.coverage["verified_trials"] == len(case_rows)
        await session.commit()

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
        initial_policy = await gate.create_policy(
            session,
            context=context,
            name=f"initial-{uuid4().hex}",
            description=None,
            policy_json={
                "rules": [
                    {"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}
                ]
            },
        )
        initial = await gate.create_decision(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=initial_policy.id,
        )
        await evidence.record_fact(
            workspace_id=run.workspace_id,
            experiment_run_id=run.id,
            kind="MODEL_ATTEMPT",
            payload_safe_json={
                "actor_role": "AGENT",
                "inference_origin": "REAL_REMOTE",
                "status": "SUCCEEDED",
                "trial_key": "post-scoring-change",
            },
            dedup_key=f"post-scoring-change-{uuid4().hex}",
            source_service="test.evaluation",
        )
        drifted_assessment = await evidence.assess_run(
            workspace_id=run.workspace_id,
            experiment_run_id=run.id,
            verifier_version=VERIFIER_VERSION,
        )
        mismatch_policy = await gate.create_policy(
            session,
            context=context,
            name=f"mismatch-{uuid4().hex}",
            description=None,
            policy_json={
                "rules": [
                    {"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}
                ]
            },
        )
        with pytest.raises(AgentHubError) as mismatch:
            await gate.regate(
                session,
                context=context,
                run_id=run.id,
                comparison_id=comparison.id,
                policy_id=mismatch_policy.id,
                supersedes_decision_id=initial.id,
                scoring_run_id=scoring.id,
                evidence_assessment_id=drifted_assessment.id,
            )
        assert mismatch.value.code == "EVALUATION_REGATE_EVIDENCE_SNAPSHOT_MISMATCH"

        changed_policy = await gate.create_policy(
            session,
            context=context,
            name=f"changed-{uuid4().hex}",
            description=None,
            policy_json={
                "rules": [
                    {"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}
                ]
            },
        )
        decision = await gate.regate(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=changed_policy.id,
            supersedes_decision_id=initial.id,
            scoring_run_id=scoring.id,
            evidence_assessment_id=assessment.id,
            evidence_assessment_hash=assessment.assessment_hash,
        )

        assert decision.status == "FAIL", {
            "reasons": decision.reasons,
            "rule_results": decision.rule_results,
            "scoring_metrics": scoring.metrics_snapshot["per_variant"],
        }
        assert decision.scoring_run_id == scoring.id
        assert decision.evidence_assessment_id == assessment.id
