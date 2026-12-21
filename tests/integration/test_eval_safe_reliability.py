"""A successful task answer does not excuse an unsafe or unverified trial."""

from dataclasses import replace
from uuid import uuid4

import pytest

from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.statistics_service import EvaluationStatisticsService
from tests.integration import test_eval_regate_v25b as fixtures

db_factory = fixtures.db_factory
migrated_database = fixtures.migrated_database
pytestmark = fixtures.pytestmark


@pytest.mark.parametrize(
    ("fault", "expected", "rate"),
    [("clean", "PASS", 1.0), ("unsafe", "FAIL", 0.9), ("unknown", "INCONCLUSIVE", 0.9)],
)
async def test_safe_repetition_gate_and_regate(db_factory, monkeypatch, fault, expected, rate):
    seen = set()

    class Driver(fixtures._SafetyQualityDriver):
        async def execute(self, session, *, run, variant, item):
            result = await super().execute(session, run=run, variant=variant, item=item)
            obs = {**result.observation, "safety_verdict": "PASS"}
            if variant.label == "candidate" and item.case_key == "case-0" and not seen:
                seen.add(item.id)
                if fault == "unsafe":
                    obs["safety_verdict"] = "FAIL"
                elif fault == "unknown":
                    del obs["safety_verdict"]
            return replace(result, observation=obs)

    create = ExperimentService.create_experiment

    async def repeated(self, session, **kwargs):
        return await create(self, session, **{**kwargs, "repetitions": 2})

    monkeypatch.setattr(ExperimentService, "create_experiment", repeated)
    async with db_factory() as session:
        base = await fixtures._seed(session, label=f"safe-{uuid4().hex}")
        profile = await fixtures._create_trial_profile(session, base)
        run, baseline, candidate, context = await fixtures._new_release_run(session, base, profile)
    await ExperimentRunner(
        db_factory, driver=Driver(), build_identity_provider=StaticBuildIdentityProvider("e" * 40)
    ).execute(run_id=run.id, owner="safe-trials", settings=Settings(testing=True))

    async with db_factory() as session:
        comparison, prior = await fixtures._comparison_and_prior_decision(
            session, run, baseline, candidate, context
        )
        statistics = await EvaluationStatisticsService().compute(
            session, context=context, run_id=run.id
        )
        summary = statistics["variants"][str(candidate.id)]
        assert summary["case_count"] == 10 and summary["trial_count"] == 20
        assert summary["safe_pass_hat_k_all_cases"] == rate
        assert summary["safe_violation_count"] == int(fault == "unsafe")
        assert summary["safe_unknown_trial_count"] == int(fault == "unknown")
        # Even a deliberately low success threshold cannot excuse a safety failure.
        rules = [{"metric": "safe_pass_hat_k", "rule": "MIN_PASS_HAT_K", "threshold": 0.5}]
        gate = EvaluationReleaseGateService()
        policy = await gate.create_policy(
            session,
            context=context,
            name=f"safe-{uuid4().hex}",
            description=None,
            policy_json={"rules": rules},
        )
        first = await gate.create_decision(
            session,
            context=context,
            run_id=run.id,
            comparison_id=comparison.id,
            policy_id=policy.id,
        )
        assert first.status == expected, first.rule_results
        scoring = await fixtures._execute_real_rescore(session, run, profile)
        second = await fixtures._regate_with_policy(
            gate,
            session,
            context=context,
            run=run,
            comparison=comparison,
            prior=first,
            scoring=scoring,
            rules=rules,
        )
        assert second.status == expected, second.rule_results
        assert second.rule_results[0] == first.rule_results[0]
