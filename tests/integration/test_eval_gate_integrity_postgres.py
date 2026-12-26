"""PostgreSQL checks for the persisted gate and activation boundary (synthetic only)."""

from uuid import uuid4

import pytest
from sqlalchemy import update

from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationExperimentCaseResult,
    EvaluationExperimentComparison,
)
from packages.evaluation.release_adapter import ReleaseQualification
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import ExperimentRunner
from tests.integration.test_agent_release_activation import _VerifiedCountingDriver
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7ef_ablation_release_gate import (
    _release_run,
)
from tests.integration.test_m7ef_ablation_release_gate import db_factory as db_factory
from tests.integration.test_m7ef_ablation_release_gate import migrated_database as migrated_database
from tests.integration.test_m7ef_ablation_release_gate import pytestmark as release_marks

pytestmark = release_marks


@pytest.mark.asyncio
async def test_complete_request_plan_and_verified_level_survive_round_trip_but_not_swapped_ids(
    db_factory,
):
    async with db_factory() as session:
        base = await _seed(session, label=f"gate-receipt-{uuid4().hex}")
        run, a, b, context = await _release_run(session, base, ("first", "second"))
    await ExperimentRunner(
        db_factory,
        driver=_VerifiedCountingDriver(db_factory),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    ).execute(run_id=run.id, owner="gate-receipt", settings=Settings(testing=True))
    service = EvaluationMetricsService()
    gate = EvaluationReleaseGateService()
    async with db_factory() as session:
        for variant, duration in ((a, 100), (b, 80)):
            await session.execute(
                update(EvaluationExperimentCaseResult)
                .where(
                    EvaluationExperimentCaseResult.experiment_run_id == run.id,
                    EvaluationExperimentCaseResult.experiment_variant_id == variant.id,
                )
                .values(latency_ms=duration)
            )
        await session.commit()
        await service.materialize_metrics(session, context=context, run_id=run.id)
        comparison = await service.create_comparison(
            session,
            context=context,
            run_id=run.id,
            baseline_variant_id=a.id,
            candidate_variant_id=b.id,
        )
        assert comparison.metrics["latency_p95_ms"]["absolute_delta"] == -20
        policy = await gate.create_policy(
            session,
            context=context,
            name=f"verified-{uuid4()}",
            description=None,
            policy_json={
                "rules": [
                    {
                        "metric": "evidence_level",
                        "rule": "REQUIRED_EVIDENCE_LEVEL",
                        "level": "DETERMINISTIC_CONFORMANCE",
                        "require_verified": True,
                    },
                    {"metric": "task_success", "rule": "NO_REGRESSION"},
                    {
                        "metric": "latency_p95_ms",
                        "rule": "TRADEOFF",
                        "tolerance": 0.1,
                        "compensation_metric": "task_success",
                        "min_compensation_gain": 0.01,
                    },
                ]
            },
        )
        keys = dict(context=context, run_id=run.id, comparison_id=comparison.id)
        decision_keys = dict(**keys, policy_id=policy.id)
        decision = await gate.create_decision(session, **decision_keys)
        assert decision.status == "PASS"
        assert decision.evidence_assessment_id and decision.evidence_assessment_hash
        assert decision.rule_results[0]["actual_level"] == "DETERMINISTIC_CONFORMANCE"
        digest = decision.decision_hash
        decision_id = decision.id

    async with db_factory() as session:
        assert (await gate.get_decision(session, **decision_keys)).decision_hash == digest
        await ReleaseQualification().qualify(session, **decision_keys, decision_id=decision_id)
        # Simulate an inconsistent restore within the same workspace and experiment.
        # Keep the original ordered hashes. Never commit the inconsistent state.
        await session.execute(
            update(EvaluationExperimentComparison)
            .where(
                EvaluationExperimentComparison.id == comparison.id,
            )
            .values(baseline_variant_id=b.id, candidate_variant_id=a.id)
        )
        for read, kwargs in [
            (service.get_comparison, keys),
            (service.get_comparisons, dict(context=context, run_id=run.id)),
            (gate.create_decision, decision_keys),
            (gate.get_decision, decision_keys),
            (gate.list_decisions, keys),
            (gate.regate, dict(**decision_keys, supersedes_decision_id=decision_id)),
            (ReleaseQualification().qualify, dict(**decision_keys, decision_id=decision_id)),
        ]:
            with pytest.raises(AgentHubError) as err:
                await read(session, **kwargs)
            assert err.value.code == "EVALUATION_COMPARISON_INTEGRITY_ERROR"
        await session.rollback()
    async with db_factory() as session:
        assert (await gate.get_decision(session, **decision_keys)).decision_hash == digest
