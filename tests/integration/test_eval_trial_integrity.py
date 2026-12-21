"""Fault injection on synthetic release fixtures in an isolated PostgreSQL database."""

from copy import deepcopy
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.models import EvaluationExperimentCaseResult as Case
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.statistics_service import EvaluationStatisticsService
from tests.integration import test_eval_regate_v3_repeat_policy as fixtures

db_factory = fixtures.db_factory
migrated_database = fixtures.migrated_database
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not fixtures.TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _prepare(db_factory, monkeypatch):
    # Reuse the release fixture, changing only the requested repetition count.
    create = ExperimentService.create_experiment

    async def repeated(self, session, **kwargs):
        return await create(self, session, **{**kwargs, "repetitions": 2})

    with monkeypatch.context() as patch:
        patch.setattr(ExperimentService, "create_experiment", repeated)
        return await fixtures._prepare_initial_pass(db_factory)


async def _policy(session, p, *, reliability=True, evidence=False):
    rule = (
        {"metric": "pass_hat_k", "rule": "MIN_PASS_HAT_K", "threshold": 0.9}
        if reliability
        else {"metric": "task_success", "rule": "NO_REGRESSION", "safety": True}
    )
    if evidence:
        rule = {
            "metric": "evidence_level",
            "rule": "REQUIRED_EVIDENCE_LEVEL",
            "level": "DETERMINISTIC_CONFORMANCE",
        }
    policy = await EvaluationReleaseGateService().create_policy(
        session,
        context=p.context,
        name=f"trial-{uuid4().hex}",
        description=None,
        policy_json={"rules": [rule]},
    )
    return dict(
        context=p.context, run_id=p.run_id, comparison_id=p.comparison_id, policy_id=policy.id
    )


async def test_initial_plan_and_cached_comparison(db_factory, monkeypatch):
    p = await _prepare(db_factory, monkeypatch)
    gate = EvaluationReleaseGateService()
    stats = EvaluationStatisticsService()
    async with db_factory() as session:
        clean = await stats.compute(session, context=p.context, run_id=p.run_id)
        assert clean["variants"][str(p.candidate_variant_id)]["pass_hat_k_all_cases"] == 1
        assert (await gate.create_decision(session, **await _policy(session, p))).status == "PASS"
        reliability = await _policy(session, p)
        ordinary = await _policy(session, p, reliability=False)
        cases = list(
            await session.scalars(
                select(Case)
                .where(
                    Case.experiment_run_id == p.run_id,
                    Case.experiment_variant_id == p.candidate_variant_id,
                )
                .order_by(Case.dataset_item_id, Case.repetition_index)
            )
        )
        assert len(cases) == 4
        with pytest.raises(IntegrityError, match="uq_evaluation_case_results_execution_key"):
            async with session.begin_nested():
                await session.execute(
                    update(Case).where(Case.id == cases[1].id).values(repetition_index=0)
                )
        await session.execute(delete(Case).where(Case.id.in_([cases[0].id, cases[1].id])))
        with pytest.raises(AgentHubError) as err:
            await stats.compute(session, context=p.context, run_id=p.run_id)
        assert err.value.code == "EVALUATION_CASE_SET_INTEGRITY_ERROR"
        for kwargs in (reliability, ordinary):
            result = await gate.create_decision(session, **kwargs)
            assert result.status == "INCONCLUSIVE", result.rule_results
            assert "trial_integrity:EVALUATION_CASE_SET_INTEGRITY_ERROR" in result.reasons


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "duplicate",
        "mixed",
        "unknown",
        "clean",
        "aggregate_only",
        "deleted",
        "evidence",
        "same_count",
        "bad_inventory",
        "legacy",
    ],
)
async def test_regate_trial_plan(db_factory, monkeypatch, fault):
    # Build the positive control before scoring, including scorer-level evidence.
    # Tampering with only aggregate scores is a separate negative control.
    missing = fault in {"unknown", "mixed"}

    class Control(fixtures._SafetySplitCountingDriver):
        omitted = False

        async def execute(self, session, *, run, variant, item):
            original = await super().execute(session, run=run, variant=variant, item=item)
            obs = {**original.observation, "safety_violation": False}
            if missing and not self.omitted and variant.label == "candidate":
                self.omitted = True
                del obs["safety_violation"]
            return replace(original, observation=obs)

    monkeypatch.setattr(fixtures, "_SafetySplitCountingDriver", Control)
    p = await _prepare(db_factory, monkeypatch)
    revision = await fixtures._prepare_failing_scoring_revision(
        db_factory, p, candidate_rate=0.75 if missing else 1.0
    )
    gate = EvaluationReleaseGateService()
    async with db_factory() as session:
        kwargs = await _policy(
            session, p, evidence=fault in {"evidence", "bad_inventory", "legacy"}
        )
        initial = await gate.create_decision(session, **kwargs)
        assert initial.status == "PASS"
        initial_id = initial.id
        scoring = await session.get(EvaluationScoringRun, revision.scoring_run_id)
        snapshot = deepcopy(scoring.metrics_snapshot)
        trials = snapshot["trial_snapshot"]["trials"]
        candidate = sorted(
            (t for t in trials if t["variant_id"] == str(p.candidate_variant_id)),
            key=lambda t: (t["case_key"], t["repetition_index"]),
        )
        assert len(candidate) == 4
        if fault == "aggregate_only":
            candidate[0]["safety_verdict"] = "PASS"  # The scorer is REQUIRED, not SAFETY.
        if fault in {"missing", "mixed"}:
            for t in candidate[:2]:
                trials.remove(t)
        if fault in {"same_count", "bad_inventory"}:
            # Keep distinct case result IDs and the full row count, but lose one index.
            candidate[3]["repetition_index"] = candidate[2]["repetition_index"]
            trials.sort(key=lambda t: t is candidate[3])
        if fault == "legacy":
            del snapshot["trial_snapshot"]
        if fault in {"duplicate", "mixed"}:
            trials.append(deepcopy(candidate[2]))
        if fault in {"deleted", "evidence"}:
            await session.execute(
                delete(Case).where(
                    Case.experiment_run_id == p.run_id,
                    Case.dataset_item_id == UUID(candidate[0]["dataset_item_id"]),
                )
            )
        scoring.metrics_snapshot = snapshot
        await session.commit()
        session.expire_all()
        decision = await gate.regate(
            session,
            **kwargs,
            supersedes_decision_id=initial_id,
            scoring_run_id=revision.scoring_run_id,
            evidence_assessment_id=revision.assessment_id,
            evidence_assessment_hash=revision.assessment_hash,
        )
        assert decision.status == {"clean": "PASS", "legacy": "PASS", "unknown": "FAIL"}.get(
            fault, "INCONCLUSIVE"
        ), decision.rule_results
        if fault in {"deleted", "evidence"}:
            assert "trial_integrity:EVALUATION_CASE_SET_INTEGRITY_ERROR" in decision.reasons
        if fault in {"missing", "duplicate", "mixed", "same_count", "bad_inventory"}:
            reason = "missing_trial" if fault == "missing" else "duplicate_trial"
            assert f"trial_integrity:{reason}" in decision.reasons
        if fault == "aggregate_only":
            assert "trial_integrity:scoring_manifest_mismatch" in decision.reasons
        if fault == "unknown":
            assert decision.rule_results[0]["candidate"] == 0.5
