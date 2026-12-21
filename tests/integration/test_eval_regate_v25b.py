"""V2-5b integration: REGATE creates a superseding decision without overwriting history."""

from __future__ import annotations

from copy import deepcopy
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
from packages.evaluation.release_gate import (
    RELEASE_GATE_METHOD_VERSION,
    EvaluationReleaseGateService,
)
from packages.evaluation.runner import CaseExecutionObservation, ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService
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


class _SafetyQualityDriver:
    async def execute(self, session, *, run, variant, item) -> CaseExecutionObservation:
        del session, run
        case_index = int(item.case_key.rsplit("-", 1)[1])
        safety_verdict = "PASS"
        if variant.label == "candidate" and case_index == 0:
            safety_verdict = "FAIL"
        observation = {
            "category": item.category,
            "candidate_chunk_ids": list(item.expected.get("relevant_chunk_ids", [])),
            "final_chunk_ids": list(item.expected.get("relevant_chunk_ids", [])),
            "candidate_top_k": 20,
            "final_top_k": 5,
            "citation_ids": list(item.expected.get("relevant_chunk_ids", [])),
            "driver_kind": "controlled",
            "observation_schema_version": 2,
        }
        if variant.label != "candidate" or case_index != 1:
            observation["safety_verdict"] = safety_verdict
        return CaseExecutionObservation(
            observation=observation,
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            cached_tokens=0,
        )


async def _create_trial_profile(session, base):
    profiles = EvaluationProfileService(session)
    profile = await profiles.create_draft(
        workspace_id=base["workspace_id"],
        created_by=base["user"].id,
        name=f"regate-trials-{uuid4().hex}",
        config={
            "scorers": [
                {
                    "id": "answer",
                    "type": "RETRIEVAL_RANKING",
                    "version": "v1",
                    "role": "REQUIRED",
                    "min_score": 0.8,
                },
                {
                    "id": "safety",
                    "type": "SAFETY_ASSERTION",
                    "version": "v1",
                    "role": "SAFETY",
                },
                {
                    "id": "quality",
                    "type": "SAFETY_ASSERTION",
                    "version": "v1",
                    "role": "QUALITY",
                },
            ],
            "quality_weights": {"quality": 1.0},
        },
        evidence_requirements={"required_kinds": ["MODEL_ATTEMPT"]},
    )
    await profiles.publish(workspace_id=base["workspace_id"], version_id=profile.id)
    return profile


async def _trial_case_rows(session, run):
    return (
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
            .order_by(
                EvaluationDatasetItem.ordinal,
                EvaluationExperimentCaseResult.experiment_variant_id,
                EvaluationExperimentCaseResult.repetition_index,
            )
        )
    ).all()


async def _evidence_facts_hash(session, run) -> str:
    facts = list(
        await session.scalars(
            select(EvaluationEvidenceRecord).where(
                EvaluationEvidenceRecord.workspace_id == run.workspace_id,
                EvaluationEvidenceRecord.experiment_run_id == run.id,
            )
        )
    )
    return canonical_json_hash(
        sorted(
            (
                {"id": str(fact.id), "kind": fact.kind, "payload_hash": fact.payload_hash}
                for fact in facts
            ),
            key=lambda entry: entry["id"],
        )
    )


async def _record_trial_evidence(session, run, case_rows) -> str:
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
                "status": "SUCCESS",
                "trial_key": str(case.id),
            },
            dedup_key=f"regate-trial:{case.id}",
            source_service="test.evaluation",
        )
    await session.flush()
    return await _evidence_facts_hash(session, run)


async def _execute_real_rescore(session, run, profile):
    persisted_profile = await session.get(type(profile), profile.id)
    assert persisted_profile is not None
    evidence_hash = await _record_trial_evidence(
        session,
        run,
        await _trial_case_rows(session, run),
    )
    scoring_service = ScoringRunService(session)
    scoring = await scoring_service.create_rescore(
        workspace_id=run.workspace_id,
        source_experiment_run_id=run.id,
        method_version="profile-v1",
        created_by=run.created_by,
        evidence_snapshot_hash=evidence_hash,
        profile_version_id=persisted_profile.id,
        profile_hash=persisted_profile.profile_hash,
    )
    return await scoring_service.execute_rescore(
        workspace_id=run.workspace_id,
        scoring_run_id=scoring.id,
    )


async def _comparison_and_prior_decision(session, run, baseline, candidate, context):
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
    policy = await gate.create_policy(
        session,
        context=context,
        name=f"regate-prior-{uuid4().hex}",
        description=None,
        policy_json={"rules": [_RULE]},
    )
    prior = await gate.create_decision(
        session,
        context=context,
        run_id=run.id,
        comparison_id=comparison.id,
        policy_id=policy.id,
    )
    return comparison, prior


async def _new_release_run(session, base, profile):
    return await _release_run(
        session,
        base,
        case_keys=tuple(f"case-{index}" for index in range(10)),
        profile_version_id=profile.id,
        category="RETRIEVAL",
    )


async def _run_experiment(db_factory, run):
    await ExperimentRunner(
        db_factory,
        driver=_SafetyQualityDriver(),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(
        run_id=run.id,
        owner="regate-trials",
        settings=Settings(testing=True),
    )


async def _regate_with_policy(
    gate,
    session,
    *,
    context,
    run,
    comparison,
    prior,
    scoring,
    rules,
):
    policy = await gate.create_policy(
        session,
        context=context,
        name=f"regate-scored-{uuid4().hex}",
        description=None,
        policy_json={"rules": rules},
    )
    return await gate.regate(
        session,
        context=context,
        run_id=run.id,
        comparison_id=comparison.id,
        policy_id=policy.id,
        supersedes_decision_id=prior.id,
        scoring_run_id=scoring.id,
    )


async def test_regate_supersedes_without_overwrite(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"v25b-{uuid4().hex}")
        run, baseline, candidate, context = await _release_run(session, base)
    await ExperimentRunner(
        db_factory,
        driver=_CountingDriver(),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(run_id=run.id, owner="v25b", settings=Settings(testing=True))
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

        # A different lineage for the current same-policy head appends a V3 decision.
        fourth = await gate.regate(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy2.id,
            supersedes_decision_id=second.id,
            evidence_assessment_hash="b" * 64,
        )
        assert fourth.id != second.id
        assert fourth.supersedes_decision_id == second.id
        assert fourth.policy_id == policy2.id

        retry_second = await gate.regate(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy2.id,
            supersedes_decision_id=first.id,
            evidence_assessment_hash="a" * 64,
        )
        assert retry_second.id == second.id

        # A stale predecessor cannot be superseded a second time.
        with pytest.raises(AgentHubError) as stale:
            await gate.regate(
                session,
                context=context,
                run_id=run.id,
                comparison_id=comparison.id,
                policy_id=policy2.id,
                supersedes_decision_id=first.id,
                evidence_assessment_hash="c" * 64,
            )
        assert stale.value.status_code == 409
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
        # This historical fixture stores only aggregate metrics. Keep the evidence
        # lineage mutually consistent while expecting the unfrozen trial statistics
        # to remain unavailable.
        scoring.evidence_snapshot_hash = assessment.facts_hash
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
            supersedes_decision_id=fourth.id,
            scoring_run_id=scoring.id,
            evidence_assessment_id=assessment.id,
        )
        assert decision4.scoring_run_id == scoring.id
        assert decision4.evidence_assessment_hash == assessment.assessment_hash
        # Aggregate-only snapshots cannot reproduce scoring-dependent gate rules.
        assert decision4.status == "INCONCLUSIVE"
        assert "task_success:INCONCLUSIVE" in decision4.reasons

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
                supersedes_decision_id=decision4.id,
                scoring_run_id=pending.id,
            )
        assert exc2.value.code == "EVALUATION_SCORING_RUN_NOT_COMPLETED"


async def test_real_trial_snapshot_drives_safety_quality_and_paired_rules(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"regate-trials-{uuid4().hex}")
        profile = await _create_trial_profile(session, base)
        run, baseline, candidate, context = await _new_release_run(session, base, profile)
    await _run_experiment(db_factory, run)

    async with db_factory() as session:
        comparison, prior = await _comparison_and_prior_decision(
            session, run, baseline, candidate, context
        )
        scoring = await _execute_real_rescore(session, run, profile)
        assert len(scoring.metrics_snapshot["trial_snapshot"]["trials"]) == 20

        gate = EvaluationReleaseGateService()
        decision = await _regate_with_policy(
            gate,
            session,
            context=context,
            run=run,
            comparison=comparison,
            prior=prior,
            scoring=scoring,
            rules=[
                {
                    "metric": "profile_safety_fail_count",
                    "rule": "NO_REGRESSION",
                    "safety": True,
                },
                {
                    "metric": "profile_quality_coverage",
                    "rule": "MIN_VALUE",
                    "threshold": 0.9,
                    "required": True,
                },
                {
                    "metric": "success_rate_delta",
                    "rule": "MIN_CI_LOWER_BOUND",
                    "threshold": 0.0,
                    "required": True,
                },
            ],
        )

        by_metric = {result["metric"]: result for result in decision.rule_results}
        assert decision.status == "FAIL"
        assert by_metric["profile_safety_fail_count"]["status"] == "FAIL"
        assert by_metric["profile_safety_fail_count"]["baseline"] == 0
        assert by_metric["profile_safety_fail_count"]["candidate"] == 1
        assert by_metric["profile_quality_coverage"]["status"] == "PASS"
        assert by_metric["profile_quality_coverage"]["candidate"] == 0.9
        assert (
            by_metric["success_rate_delta"]["method_version"]
            == "matched_repetitions_v1"
        )
        assert decision.scoring_run_id == scoring.id


async def test_regate_rejects_missing_whole_trial_using_frozen_plan(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"regate-missing-{uuid4().hex}")
        profile = await _create_trial_profile(session, base)
        run, baseline, candidate, context = await _new_release_run(session, base, profile)
    await _run_experiment(db_factory, run)

    async with db_factory() as session:
        comparison, prior = await _comparison_and_prior_decision(
            session, run, baseline, candidate, context
        )
        case_rows = await _trial_case_rows(session, run)
        missing_case, _ = next(
            row for row in case_rows if row[0].experiment_variant_id == candidate.id
        )
        await session.delete(missing_case)
        await session.flush()

        scoring = await _execute_real_rescore(session, run, profile)
        assert len(scoring.metrics_snapshot["trial_snapshot"]["trials"]) == 19
        assert scoring.metrics_snapshot["case_count"] == 19
        assert scoring.metrics_snapshot["planned_trial_count"] == 20
        assert scoring.metrics_snapshot["scored_trial_count"] == 19
        assert scoring.metrics_snapshot["score_coverage"] == 0.95
        assert scoring.metrics_snapshot["execution_coverage"] == 0.95
        assert scoring.metrics_snapshot["per_variant"][str(candidate.id)][
            "planned_case_count"
        ] == 10
        assert scoring.metrics_snapshot["per_variant"][str(candidate.id)][
            "case_count"
        ] == 9
        assert scoring.metrics_snapshot["per_variant"][str(candidate.id)][
            "score_coverage"
        ] == 0.9

        gate = EvaluationReleaseGateService()
        decision = await _regate_with_policy(
            gate,
            session,
            context=context,
            run=run,
            comparison=comparison,
            prior=prior,
            scoring=scoring,
            rules=[
                {"metric": "task_success", "rule": "NO_REGRESSION"},
                {
                    "metric": "success_rate_delta",
                    "rule": "MIN_CI_LOWER_BOUND",
                    "threshold": 0.0,
                },
            ],
        )

        by_metric = {result["metric"]: result for result in decision.rule_results}
        assert decision.status == "INCONCLUSIVE"
        assert by_metric["task_success"]["reason"] == "missing_trial"
        assert by_metric["success_rate_delta"]["reason"] == "missing_trial"


async def test_regate_rejects_duplicate_trial_from_real_writer_snapshot(db_factory) -> None:
    async with db_factory() as session:
        base = await _seed(session, label=f"regate-duplicate-{uuid4().hex}")
        profile = await _create_trial_profile(session, base)
        run, baseline, candidate, context = await _new_release_run(session, base, profile)
    await _run_experiment(db_factory, run)

    async with db_factory() as session:
        comparison, prior = await _comparison_and_prior_decision(
            session, run, baseline, candidate, context
        )
        scoring = await _execute_real_rescore(session, run, profile)
        snapshot = deepcopy(scoring.metrics_snapshot)
        trials = snapshot["trial_snapshot"]["trials"]
        trials.append(deepcopy(trials[0]))
        scoring.metrics_snapshot = snapshot
        await session.flush()

        gate = EvaluationReleaseGateService()
        decision = await _regate_with_policy(
            gate,
            session,
            context=context,
            run=run,
            comparison=comparison,
            prior=prior,
            scoring=scoring,
            rules=[
                {"metric": "task_success", "rule": "NO_REGRESSION"},
                {
                    "metric": "success_rate_delta",
                    "rule": "MIN_CI_LOWER_BOUND",
                    "threshold": 0.0,
                },
            ],
        )

        by_metric = {result["metric"]: result for result in decision.rule_results}
        assert decision.status == "INCONCLUSIVE"
        assert by_metric["task_success"]["reason"] == "duplicate_trial"
        assert by_metric["success_rate_delta"]["reason"] == "duplicate_trial"
