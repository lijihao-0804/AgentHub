"""Frozen comparisons may only support a new decision for their original trial plan."""

from copy import deepcopy

import pytest
from sqlalchemy import delete, select

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.models import (
    EvaluationExperiment,
)
from packages.evaluation.models import (
    EvaluationExperimentCaseResult as Case,
)
from packages.evaluation.models import (
    EvaluationExperimentRun as Run,
)
from packages.evaluation.release_gate import EvaluationReleaseGateService
from tests.integration import test_eval_trial_integrity as base

db_factory = base.db_factory
migrated_database = base.migrated_database
pytestmark = base.pytestmark


@pytest.mark.parametrize("fault", ["pending", "shrink", "git_commit", "empty_spec", "dataset_hash"])
async def test_initial_gate_revalidates_plan_before_reusing_point_estimates(
    db_factory, monkeypatch, fault
):
    p = await base._prepare(db_factory, monkeypatch)
    async with db_factory() as session:
        kwargs = await base._policy(session, p, reliability=False)
        run = await session.get(Run, p.run_id)
        if fault == "shrink":
            await session.execute(
                delete(Case).where(Case.experiment_run_id == run.id, Case.repetition_index == 1)
            )
            run.repetitions = 1
        elif fault == "pending":
            case = await session.scalar(select(Case).where(Case.experiment_run_id == run.id))
            case.status = "RUNNING"
        elif fault == "empty_spec":
            experiment = await session.get(EvaluationExperiment, run.experiment_id)
            experiment.spec_json = {}
        elif fault == "git_commit":
            run.git_commit = ("f" if run.git_commit[0] != "f" else "a") * 40
        else:
            run.dataset_hash = "d" * 64
        await session.commit()
        session.expire_all()
        try:
            result = await EvaluationReleaseGateService().create_decision(session, **kwargs)
        except AgentHubError as exc:
            assert exc.code in {
                "EVALUATION_EXPERIMENT_INTEGRITY_ERROR",
                "EXPERIMENT_REPRODUCIBILITY_VIOLATION",
            }
        else:
            assert result.status == "INCONCLUSIVE", result.reasons
            assert any(reason.startswith("trial_integrity:") for reason in result.reasons)


@pytest.mark.parametrize(
    "fault",
    [
        "method_version",
        "profile_hash",
        "evidence_snapshot_hash",
        "scorers",
        "trial_scorer",
        "trial_role",
        "trial_coverage",
        "trial_safety",
        "trial_status",
        "trial_value",
        "trial_weight",
        "trial_scorer_outcome",
        "planned_trial_count",
        "schema_bool",
        "trial_bool",
        "trial_index",
        "clean",
    ],
)
async def test_regate_checks_scoring_manifest_even_for_evidence_only_policy(
    db_factory, monkeypatch, fault
):
    p = await base._prepare(db_factory, monkeypatch)
    revision = await base.fixtures._prepare_failing_scoring_revision(db_factory, p)
    gate = EvaluationReleaseGateService()
    async with db_factory() as session:
        kwargs = await base._policy(session, p, evidence=True)
        initial = await gate.create_decision(session, **kwargs)
        assert initial.status == "PASS"
        initial_id = initial.id
        scoring = await session.get(EvaluationScoringRun, revision.scoring_run_id)
        snapshot = deepcopy(scoring.metrics_snapshot)
        trial = snapshot["trial_snapshot"]["trials"][0]
        if fault == "schema_bool":
            snapshot["schema_version"] = True
        elif fault == "trial_bool":
            trial["schema_version"] = True
        elif fault == "trial_index":
            trial["repetition_index"] = 1e300
        elif fault == "trial_coverage":
            trial["coverage"]["safety"] = True
        elif fault == "trial_safety":
            trial["safety_verdict"] = "FAIL" if trial["safety_verdict"] != "FAIL" else "PASS"
        elif fault == "trial_status":
            trial["status"] = "FAIL" if trial["status"] != "FAIL" else "PASS"
        elif fault == "trial_value":
            trial["scorers"][0]["value"] = "0.9"
        elif fault == "trial_weight":
            trial["scorers"][0]["weight"] = 123.0
        elif fault == "trial_scorer_outcome":
            trial["scorers"][0]["status"] = "unrecognized"
        elif fault == "trial_scorer":
            trial["scorers"][0]["scorer_config_hash"] = "e" * 64
        elif fault == "trial_role":
            trial["scorers"][0]["role"] = "SAFETY"
        elif fault == "scorers":
            snapshot["scorers"][0]["config_hash"] = "0" * 64
        elif fault == "planned_trial_count":
            snapshot["planned_trial_count"] -= 1
        elif fault != "clean":
            snapshot[fault] = "mismatch"
        scoring.metrics_snapshot = snapshot
        await session.commit()
        session.expire_all()
        result = await gate.regate(
            session,
            **kwargs,
            supersedes_decision_id=initial_id,
            scoring_run_id=revision.scoring_run_id,
            evidence_assessment_id=revision.assessment_id,
            evidence_assessment_hash=revision.assessment_hash,
        )
        if fault == "clean":
            assert result.status == "PASS"
        else:
            assert result.status == "INCONCLUSIVE", result.reasons
            assert any(reason.startswith("trial_integrity:") for reason in result.reasons)
