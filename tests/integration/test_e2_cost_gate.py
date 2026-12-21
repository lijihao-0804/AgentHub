from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import update

from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationExperimentCaseResult
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import ExperimentRunner
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7ef_ablation_release_gate import (
    _CountingDriver,
    _release_run,
)
from tests.integration.test_m7ef_ablation_release_gate import (
    db_factory as db_factory,
)
from tests.integration.test_m7ef_ablation_release_gate import (
    migrated_database as migrated_database,
)
from tests.integration.test_m7ef_ablation_release_gate import (
    pytestmark as release_marks,
)

pytestmark = release_marks
COST = "cost_per_successful_execution"


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["CNY", "USD"])
async def test_cost_comparison_to_persisted_release_decisions(db_factory, currency):
    async with db_factory() as session:
        base = await _seed(session, label=f"e2-{uuid4().hex}")
        run, baseline, candidate, context = await _release_run(session, base)
    runner = ExperimentRunner(
        db_factory,
        driver=_CountingDriver(),
        build_identity_provider=StaticBuildIdentityProvider("e" * 40),
    )
    await runner.execute(run_id=run.id, owner="e2-test", settings=Settings(testing=True))

    async with db_factory() as session:
        for variant, amount, unit in [(baseline, "0.8", "USD"), (candidate, "0.9", currency)]:
            await session.execute(
                update(EvaluationExperimentCaseResult)
                .where(
                    EvaluationExperimentCaseResult.experiment_run_id == run.id,
                    EvaluationExperimentCaseResult.experiment_variant_id == variant.id,
                )
                .values(cost_amount=Decimal(amount), cost_currency=unit)
            )
        await session.commit()
        service = EvaluationMetricsService()
        await service.materialize_metrics(session, context=context, run_id=run.id)
        comparison = await service.create_comparison(
            session,
            context=context,
            run_id=run.id,
            baseline_variant_id=baseline.id,
            candidate_variant_id=candidate.id,
        )
        assert comparison.status == "COMPLETE"
        metric = comparison.metrics[COST]
        expected_reason = "currency_mismatch" if currency == "CNY" else "no_applicable_pairs"
        assert metric["reason"] == expected_reason
        gate = EvaluationReleaseGateService()
        for rule in ("MIN_VALUE", "MAX_VALUE", "NO_REGRESSION"):
            item = {"metric": COST, "rule": rule}
            if rule != "NO_REGRESSION":
                item["threshold"] = 0.9
            policy = await gate.create_policy(
                session,
                context=context,
                name=f"e2-{uuid4().hex}",
                description=None,
                policy_json={"rules": [item]},
            )
            keys = dict(
                context=context, run_id=run.id, comparison_id=comparison.id, policy_id=policy.id
            )
            decision = await gate.create_decision(session, **keys)
            result = decision.rule_results[0]
            if currency == "CNY" or rule == "NO_REGRESSION":
                assert decision.status == result["status"] == "INCONCLUSIVE"
                assert result["reason"] == expected_reason
                assert f"{COST}:INCONCLUSIVE" in decision.reasons
            else:
                assert decision.status == result["status"] == "PASS"
                assert result["candidate"] == 0.9
            assert decision.comparison_hash == comparison.comparison_hash
            session.expunge(decision)
            historical = await gate.get_decision(session, **keys)
            assert historical.id == decision.id
            assert historical.decision_hash == decision.decision_hash
