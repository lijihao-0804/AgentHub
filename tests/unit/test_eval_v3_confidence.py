"""Strict admission against real blind reviews in isolated SQLite, synthetic labels only."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.control_plane.rbac import MANAGE_RELEASE
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import release_gate
from packages.evaluation.calibration.reviews import (
    CalibrationSet,
    Labels,
    ReviewService,
    report_hash,
)
from packages.evaluation.calibration.service import CalibrationService
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.models import (
    EvaluationExperiment,
    EvaluationExperimentRun,
    EvaluationReleaseGateDecision,
)
from packages.evaluation.scoring.identity import verify_profile_identity
from packages.evaluation.scoring.judge_v2 import calibration_prompt_version
from packages.evaluation.scoring.registry import profile_config_hash, validate_evidence_requirements
from packages.evaluation.scoring.service import EvaluationProfileService, recheck_strict_run
from tests.unit.test_eval05_calibration import session as memory_session
from tests.unit.test_eval08_judge_v2 import setup as synthetic_judge

session = memory_session
HIGH = {"mode": "strict-v1", "risk": "HIGH"}


@pytest.mark.parametrize(
    "bad",
    [
        None,
        False,
        {},
        {"risk": "HIGH"},
        {**HIGH, "mode": "off"},
        {**HIGH, "risk": "low"},
        {**HIGH, "upper_95": 0},
        {**HIGH, "min_negative_families": True},
    ],
)
def test_strict_schema_fails_closed(bad):
    with pytest.raises(AgentHubError) as error:
        validate_evidence_requirements({"semantic_confidence": bad})
    assert error.value.status_code == 422


async def calibration(session, n=59, case="ok"):
    _, judge, config = synthetic_judge()
    ws, actor = uuid4(), uuid4()
    profiles = EvaluationProfileService(session)
    first = await profiles.create_draft(
        workspace_id=ws, created_by=actor, name="synthetic", config=config
    )
    rubric = await CalibrationService(session).create_rubric(
        workspace_id=ws,
        created_by=actor,
        name="answer-quality",
        version="1",
        dimensions={d.name: d.guidance for d in judge.rubric.dimensions},
    )
    labels = {str(i): "REJECT" if i < n else "PASS" for i in range(2 * n)}
    rows = [
        dict(
            key=k,
            split="HOLDOUT",
            prompt=f"question {k}",
            answer=k,
            reference="synthetic",
            prediction=label,
            family_id=k,
        )
        for k, label in labels.items()
    ]
    if case == "clones":
        for row in rows[:n]:
            row["family_id"] = "one"
    if case == "no-families":
        for row in rows:
            row.pop("family_id")
    if case == "alias":
        rows[1]["prompt"] = "QUESTION  ０"
    if case == "no-reference":
        rows[0]["reference"] = None
    if case == "one-error":
        rows[0]["prediction"] = "PASS"
    if case == "dev":
        rows[0]["split"] = "DEV"
    reviews = ReviewService(session, ws)
    run = await reviews.create(
        actor,
        CalibrationSet(
            profile_id=first.profile_id,
            scorer_id="semantic",
            rubric_version_id=rubric.id,
            language="en",
            model=judge.profile.model,
            samples=rows,
            prompt_version=calibration_prompt_version(config["scorers"][0]),
        ),
    )
    await reviews.review(run.id, uuid4(), Labels(labels=labels))
    other = {**labels, "0": "PASS"}
    if case == "opposed":
        other = {k: "PASS" if label == "REJECT" else "REJECT" for k, label in labels.items()}
    await reviews.review(run.id, uuid4(), Labels(labels=other))
    await reviews.adjudicate(
        run.id, uuid4(), Labels(labels={k: v for k, v in labels.items() if other[k] != v})
    )
    assert run.status == "CALIBRATED"

    async def publish(policy=HIGH):
        evidence = {
            "semantic_calibrations": {
                "semantic": {"report_id": str(run.id), "report_hash": run.report_hash},
            }
        }
        if policy is not None:
            evidence["semantic_confidence"] = policy
        version = await profiles.create_draft(
            workspace_id=ws,
            created_by=actor,
            profile_id=first.profile_id,
            config=config,
            evidence_requirements=evidence,
        )
        return await profiles.publish(workspace_id=ws, version_id=version.id)

    return run, publish, judge.scoring_manifest


@pytest.mark.asyncio
async def test_v2_blocks_opposed_reviewers_even_when_model_matches_resolution(session):
    run, publish, _ = await calibration(session, case="opposed")
    frozen = run.report_hash
    assert run.metrics["cohen_kappa"] == 1
    await publish(HIGH)
    with pytest.raises(AgentHubError) as caught:
        await publish({"mode": "strict-v2", "risk": "HIGH"})
    assert caught.value.code == "EVALUATION_CALIBRATION_INSUFFICIENT"
    assert run.report_hash == frozen


@pytest.mark.asyncio
async def test_v2_publishes_and_rejects_modified_limits(session):
    _, publish, _ = await calibration(session)
    profile = await publish({"mode": "strict-v2", "risk": "HIGH"})
    frozen = profile.evidence_requirements["semantic_confidence"]
    assert frozen["min_holdout_reviewer_kappa"] == 0.6
    with pytest.raises(AgentHubError):
        validate_evidence_requirements(
            {"semantic_confidence": {**frozen, "min_holdout_reviewer_kappa": 0}}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "n,case",
    [
        (1, "ok"),
        (58, "ok"),
        (59, "dev"),
        (59, "clones"),
        (59, "alias"),
        (59, "no-reference"),
        (59, "no-families"),
        (59, "one-error"),
    ],
)
async def test_legacy_admits_but_strict_refuses(session, n, case):
    _, publish, _ = await calibration(session, n, case)
    legacy = await publish(None)
    assert legacy.status == "PUBLISHED"
    with pytest.raises(AgentHubError) as error:
        await publish()
    assert error.value.code == "EVALUATION_CALIBRATION_INSUFFICIENT"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["metric", "gold", "reviews", "family", "coverage"])
async def test_self_consistent_outer_hash_is_insufficient(session, case):
    run, publish, _ = await calibration(session)
    data = deepcopy(run.review_set)
    if case == "metric":
        metrics = deepcopy(run.metrics)
        metrics["family_error_pass_diagnostics"]["upper_95"] = 0
        run.metrics = metrics
    if case == "gold":
        data["gold"]["0"] = "PASS"
        run.human_labels_version = canonical_json_hash(data["gold"])
    if case == "reviews":
        data["reviews"].popitem()
    if case == "family":
        data["families"]["0"] = "1"
    if case == "coverage":
        del next(iter(data["reviews"].values()))["1"]
    run.review_set = data
    run.report_hash = report_hash(run)
    await session.flush()
    with pytest.raises(AgentHubError) as error:
        await publish()
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_frozen_risk_and_diagnostic_exemption(session):
    _, publish, _ = await calibration(session, 149)
    high = await publish()
    critical = await publish({**HIGH, "risk": "CRITICAL"})
    assert high.profile_hash != critical.profile_hash
    assert critical.evidence_requirements["semantic_confidence"]["max_family_upper_95"] == 0.02
    _, _, config = synthetic_judge()
    config["scorers"][0]["role"] = "DIAGNOSTIC"
    service = EvaluationProfileService(session)
    draft = await service.create_draft(
        workspace_id=uuid4(),
        created_by=uuid4(),
        name="diagnostic",
        config=config,
        evidence_requirements={"semantic_confidence": HIGH},
    )
    await service.publish(workspace_id=draft.workspace_id, version_id=draft.id)
    assert profile_config_hash(config) == profile_config_hash(config, {})


async def live_binding(session, monkeypatch, policy=HIGH):
    report, publish, manifest = await calibration(session)
    version = await publish(policy)
    with pytest.raises(AgentHubError):
        await publish({**HIGH, "risk": "CRITICAL"})
    ws = version.workspace_id
    spec = {
        "runtime": {
            "profile": {"version_id": str(version.id), "profile_hash": version.profile_hash}
        },
        "evaluator_manifest": manifest,
    }
    exp = SimpleNamespace(
        workspace_id=ws,
        profile_version_id=version.id,
        evaluator_manifest=manifest,
        spec_json=spec,
        spec_hash=canonical_json_hash(spec),
    )
    run = SimpleNamespace(
        id=uuid4(),
        purpose="RELEASE_GATE",
        split="HOLDOUT",
        workspace_id=ws,
        profile_version_id=version.id,
        experiment_id=uuid4(),
        experiment_spec_hash=exp.spec_hash,
    )
    scalar = session.scalar

    async def query(statement):
        entity = statement.column_descriptions[0]["entity"]
        if entity is EvaluationExperiment:
            return exp
        if entity is EvaluationExperimentRun:
            return run
        if entity is EvaluationScoringRun:
            return SimpleNamespace(profile_version_id=version.id, profile_hash=version.profile_hash)
        if entity is EvaluationReleaseGateDecision:
            return None
        return await scalar(statement)

    monkeypatch.setattr(session, "scalar", query)
    return run, version, report, exp


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [False, True])
async def test_old_unsigned_judge_cannot_authorize_new_release_after_enrollment(
    session, monkeypatch, revision
):
    key = "AGENTHUB_PANEL_PUBLIC_KEYS"
    monkeypatch.delenv(key, raising=False)
    run, version, _, _ = await live_binding(session, monkeypatch, policy=None)
    original_hash = version.profile_hash
    source = uuid4() if revision else None
    await recheck_strict_run(session, run, scoring_run_id=source)
    # A different workspace's enrollment must not implicitly upgrade this one.
    monkeypatch.setenv(key, json.dumps({str(uuid4()): "1" * 64}))
    await recheck_strict_run(session, run, scoring_run_id=source)
    monkeypatch.setenv(key, json.dumps({str(run.workspace_id): "1" * 64}))
    with pytest.raises(AgentHubError) as error:
        await recheck_strict_run(session, run, scoring_run_id=source)
    assert error.value.code == "EVALUATION_CALIBRATION_REQUIRED"
    assert verify_profile_identity(version).profile_hash == original_hash


@pytest.mark.asyncio
async def test_live_admission_rechecks_drift_without_rewriting_history(session, monkeypatch):
    run, version, report, exp = await live_binding(session, monkeypatch)
    reviews = ReviewService(session, run.workspace_id)
    gold = report.review_set["gold"]
    await reviews.check_drift(report.id, uuid4(), Labels(labels=gold))
    await ExperimentService()._admit_profile(session, exp)
    await recheck_strict_run(session, run)
    await reviews.check_drift(report.id, uuid4(), Labels(labels={**gold, "0": "PASS"}))
    assert report.status == "CALIBRATED"
    with pytest.raises(AgentHubError, match="drift"):
        await ExperimentService()._admit_profile(session, exp)
    with pytest.raises(AgentHubError, match="drift"):
        await recheck_strict_run(session, run)
    assert verify_profile_identity(version).profile_hash == version.profile_hash


@pytest.mark.asyncio
@pytest.mark.parametrize("rehash", [False, True])
async def test_stripping_policy_cannot_downgrade_frozen_run(session, monkeypatch, rehash):
    run, version, _, _ = await live_binding(session, monkeypatch)
    config = verify_profile_identity(version).config
    version.evidence_requirements = {}
    if rehash:
        version.profile_hash = profile_config_hash(config)
    await session.flush()
    with pytest.raises(AgentHubError) as error:
        await recheck_strict_run(session, run)
    assert error.value.code == "EVALUATION_PROFILE_INTEGRITY_ERROR"


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [False, True])
async def test_new_release_decision_rechecks_even_with_statistics_override(
    session, monkeypatch, revision
):
    run, _, report, _ = await live_binding(session, monkeypatch)
    reviews = ReviewService(session, run.workspace_id)
    await reviews.check_drift(
        report.id, uuid4(), Labels(labels={**report.review_set["gold"], "0": "PASS"})
    )
    gate = release_gate.EvaluationReleaseGateService()
    monkeypatch.setattr(gate, "_load_policy", AsyncMock())
    monkeypatch.setattr(gate, "_load_comparison", AsyncMock())
    monkeypatch.setattr(gate, "_verify_policy", lambda _: None)
    monkeypatch.setattr(release_gate, "verify_decision_plan", AsyncMock())
    with pytest.raises(AgentHubError, match="drift"):
        await gate.create_decision(
            session,
            context=SimpleNamespace(
                workspace_id=str(run.workspace_id), permissions={MANAGE_RELEASE}
            ),
            run_id=run.id,
            comparison_id=uuid4(),
            policy_id=uuid4(),
            statistics_override={},
            scoring_run_id=uuid4() if revision else None,
        )
