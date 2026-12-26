"""Synthetic, network-free executable V2 judge and replay regressions."""

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.calibration.reviews import CalibrationSet, Labels, ReviewService
from packages.evaluation.calibration.service import CalibrationService
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.judge import (
    JUDGE_OBSERVATION_KEY,
    STRICT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    FrozenJudgeProfile,
)
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.judge_v2 import (
    KEY,
    bind_profile_judge,
    calibration_prompt_version,
    needs_profile_judge,
    score_profile_judge,
)
from packages.evaluation.scoring.registry import (
    is_scorer_available,
    profile_config_hash,
    validate_profile_config,
)
from packages.evaluation.scoring.service import EvaluationProfileService
from packages.evaluation.scoring.templates import get_template
from tests.unit.test_eval05_calibration import session as memory_session

session = memory_session


def setup():
    profile = FrozenJudgeProfile("synthetic", "judge", 0, 128, 5, str(uuid4()), str(uuid4()))
    item = NS(
        id=uuid4(),
        case_key="case",
        category="KNOWLEDGE_QA",
        input={"question": "question text"},
        expected={"answer": "reference text", "evidence": ["source text"]},
    )
    scores = {d.name: 4 for d in profile.rubric.dimensions}
    scores["evidence_grounding"] = 2
    client = NS(
        complete=AsyncMock(return_value=json.dumps({"scores": scores, "rationale": "private"}))
    )
    judge = AnswerQualityJudge(profile, client)
    config = validate_profile_config(
        {
            "scorers": [
                {
                    "id": "semantic",
                    "type": "SEMANTIC_JUDGE",
                    "role": "REQUIRED",
                    "version": "v2",
                    "judge_identity_hash": profile.identity_hash,
                    "min_score": 0.8,
                },
                {
                    "id": "ground",
                    "type": "GROUNDEDNESS",
                    "role": "QUALITY",
                    "version": "v2",
                    "judge_identity_hash": profile.identity_hash,
                },
            ],
            "quality_weights": {"ground": 1},
        }
    )
    judge.scoring_manifest = bind_profile_judge(default_evaluator_manifest(profile), config)
    return item, judge, config


async def score(item, judge, observation=None, answer="actual answer"):
    return await score_profile_judge(
        item=item,
        observation=observation or {},
        manifest=judge.scoring_manifest,
        judge=judge,
        answer=answer,
    )


def test_versions_and_full_identity_are_immutable():
    _, judge, config = setup()
    assert needs_profile_judge(judge.scoring_manifest)
    for kind in ("SEMANTIC_JUDGE", "GROUNDEDNESS"):
        assert is_scorer_available(kind, "v2") and not is_scorer_available(kind, "v1")
    for kind in ("HUMAN_REVIEW", "PAIRWISE_JUDGE"):
        assert not is_scorer_available(kind, "v2")
    assert not needs_profile_judge(default_evaluator_manifest(judge.profile))
    for alternate in (
        None,
        replace(judge.profile, model="other"),
        replace(judge.profile, rubric=STRICT_ANSWER_QUALITY_RUBRIC),
    ):
        with pytest.raises(AgentHubError):
            bind_profile_judge(default_evaluator_manifest(alternate), config)
    changed = deepcopy(config)
    changed["scorers"][0]["dimension"] = "clarity"
    assert profile_config_hash(config) != profile_config_hash(changed)
    changed["scorers"][0]["dimension"] = "missing"
    with pytest.raises(AgentHubError):
        bind_profile_judge(judge.scoring_manifest, changed)
    for key in ("implementation", "judge_identity_hash"):
        changed = deepcopy(config)
        changed["scorers"][0][key] = "fake"
        with pytest.raises(AgentHubError):
            validate_profile_config(changed)
    assert get_template("RESEARCH_QA")["quality_weights"] == {}
    opt = get_template("RESEARCH_QA", judge_profile=judge.profile)
    assert set(opt["quality_weights"]) == {"quality", "faithfulness"}
    assert get_template("RESEARCH_QA")["quality_weights"] == {}


@pytest.mark.asyncio
async def test_production_driver_shares_one_verdict_and_binds_actual_evidence():
    item, judge, config = setup()
    driver = object.__new__(AgentRuntimeEvaluationDriver)
    driver.judge = judge
    raw = {
        "observed_agent_status": "SUCCEEDED",
        "output_hash": canonical_json_hash("actual answer"),
    }
    result = await driver._score_answer(item, "actual answer", raw)
    assert KEY not in raw
    assert await score(item, judge, result) == result
    judge.client.complete.assert_awaited_once()
    prompt = judge.client.complete.await_args.kwargs["user_prompt"]
    assert all(
        text in prompt
        for text in ("actual answer", "question text", "reference text", "source text")
    )
    assert all(
        text not in json.dumps(result) for text in ("actual answer", "source text", "private")
    )
    replay = json.loads(json.dumps(result))
    reduced = evaluate_profile_case(item, replay, config)
    assert reduced.status == "PASS" and reduced.quality_score == 0.5
    assert reduced.outcomes["semantic"].value == pytest.approx(0.85)
    assert reduced.outcomes["ground"].scorer_config_hash == canonical_json_hash(
        config["scorers"][1]
    )
    config["scorers"][0]["min_score"] = 0.9
    assert evaluate_profile_case(item, replay, config).task_success == "FAIL"
    for field in (
        "judge_identity_hash",
        "judge_evaluator_version",
        "rubric_id",
        "score",
        "dimension_scores",
    ):
        bad = deepcopy(replay)
        bad[JUDGE_OBSERVATION_KEY][field] = "modified"
        assert evaluate_profile_case(item, bad, config).status == "INCONCLUSIVE"
    for field in ("binding", "rubric_hash"):
        bad = deepcopy(replay)
        bad[KEY][field] = "modified"
        assert evaluate_profile_case(item, bad, config).status == "INCONCLUSIVE"
    replay["output_hash"] = "a" * 64
    assert evaluate_profile_case(item, replay, config).status == "INCONCLUSIVE"
    item.expected["answer"] = "changed"
    assert evaluate_profile_case(item, result, config).status == "INCONCLUSIVE"


@pytest.mark.asyncio
async def test_no_reference_no_grounding_and_failed_attempt_no_retry():
    item, judge, config = setup()
    item.expected = {"citations": ["chunk-id"]}
    only = {"scorers": [config["scorers"][1]]}
    both = judge.scoring_manifest
    judge.scoring_manifest = bind_profile_judge(default_evaluator_manifest(judge.profile), only)
    assert await score(item, judge) == {}
    judge.client.complete.assert_not_awaited()
    judge.scoring_manifest = both
    assert await score(item, judge, answer="  ") == {}
    assert await score(item, judge, {"output_hash": "bad"}) == {"output_hash": "bad"}
    result = await score(item, judge)
    reduced = evaluate_profile_case(item, result, config)
    assert reduced.status == "INCONCLUSIVE" and reduced.quality_score is None
    assert reduced.outcomes["ground"].status == "UNKNOWN"
    judge.client.complete.side_effect = TimeoutError
    failed = await score(item, judge)
    assert failed[JUDGE_OBSERVATION_KEY]["status"] == "FAILED"
    assert await score(item, judge, failed) == failed
    assert evaluate_profile_case(item, failed, config).task_success == "INCONCLUSIVE"
    assert judge.client.complete.await_count == 2


@pytest.mark.asyncio
async def test_frozen_judge_reuse_no_billing_and_v1_unavailable():
    item, judge, config = setup()
    verdict = judge.verdict_from_raw(judge.client.complete.return_value)
    raw = {JUDGE_OBSERVATION_KEY: verdict, "output_hash": canonical_json_hash("actual answer")}
    result = await score(item, judge, raw, answer=None)
    judge.client.complete.assert_not_awaited()
    assert evaluate_profile_case(item, result, config).status == "PASS"
    old = {"scorers": [{"id": "legacy", "type": "SEMANTIC_JUDGE", "role": "REQUIRED"}]}
    assert evaluate_profile_case(item, result, old).outcomes["legacy"].status == "NOT_AVAILABLE"
    raw[JUDGE_OBSERVATION_KEY] = {**verdict, "score": 1}
    assert KEY not in await score(item, judge, raw)
    judge.client.complete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("historical", [True, False])
async def test_history_replays_without_calls_or_mutating_case(historical):
    item, judge, config = setup()
    item.expected["open_ended"] = True
    result = await score(item, judge)
    manifest = judge.scoring_manifest
    if historical:
        result.pop(KEY)
        manifest = default_evaluator_manifest(judge.profile)
    original = deepcopy(result)
    config["scorers"][0]["role"] = "DIAGNOSTIC"
    version = NS(
        id=uuid4(),
        workspace_id=uuid4(),
        status="PUBLISHED",
        **config,
        profile_hash=profile_config_hash(config),
        quality_threshold=None,
        evidence_requirements={},
    )
    source = NS(
        id=uuid4(),
        experiment_id=uuid4(),
        dataset_version_id=uuid4(),
        split="DEV",
        repetitions=1,
        profile_version_id=None,
    )
    scoring = NS(
        state="PENDING",
        source_experiment_run_id=source.id,
        profile_version_id=version.id,
        profile_hash=version.profile_hash,
        evidence_snapshot_hash=canonical_json_hash([]),
        method_version="v2",
    )
    case = NS(
        id=uuid4(),
        experiment_variant_id=uuid4(),
        repetition_index=0,
        observation=result,
        status="SUCCEEDED",
        failure_code=None,
    )
    db = MagicMock(spec=AsyncSession)
    spec = {"evaluator_manifest": manifest}
    source.experiment_spec_hash = canonical_json_hash(spec)
    source.status = "SUCCEEDED"
    experiment = NS(
        evaluator_manifest=manifest, spec_json=spec, spec_hash=source.experiment_spec_hash
    )
    db.scalar.side_effect = [scoring, source, experiment, version, 1]
    db.scalars.side_effect = [[], [case.experiment_variant_id]]
    db.execute.return_value = MagicMock()
    db.execute.return_value.all.return_value = [(case, item)]
    await ScoringRunService(db).execute_rescore(
        workspace_id=version.workspace_id, scoring_run_id=uuid4()
    )
    trial = scoring.metrics_snapshot["trial_snapshot"]["trials"][0]
    assert trial["quality_score"] == 0.5
    assert (
        trial["scorers"][0]["scorer_config_hash"]
        == scoring.metrics_snapshot["scorers"][0]["config_hash"]
    )
    assert result == original
    judge.client.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_required_calibration_cannot_transfer_across_judge_or_threshold(session):
    _, judge, config = setup()
    workspace, actor = uuid4(), uuid4()
    profiles = EvaluationProfileService(session)
    first = await profiles.create_draft(
        workspace_id=workspace, created_by=actor, name="example", config=config
    )
    with pytest.raises(AgentHubError, match="calibrated"):
        await profiles.publish(workspace_id=workspace, version_id=first.id)
    rubric = await CalibrationService(session).create_rubric(
        workspace_id=workspace,
        created_by=actor,
        name="answer-quality",
        version="1",
        dimensions={d.name: d.guidance for d in judge.rubric.dimensions},
    )
    reviews = ReviewService(session, workspace)
    labels = {"a": "PASS", "b": "REJECT"}
    run = await reviews.create(
        actor,
        CalibrationSet(
            profile_id=first.profile_id,
            scorer_id="semantic",
            rubric_version_id=rubric.id,
            language="en",
            model=judge.profile.model,
            prompt_version=calibration_prompt_version(config["scorers"][0]),
            samples=[
                dict(key=k, split="HOLDOUT", prompt=k, answer=k, prediction=v)
                for k, v in labels.items()
            ],
        ),
    )
    for _ in range(2):
        await reviews.review(run.id, uuid4(), Labels(labels=labels))
    await reviews.adjudicate(run.id, actor, Labels(labels={}))

    async def publish():
        version = await profiles.create_draft(
            workspace_id=workspace,
            created_by=actor,
            profile_id=first.profile_id,
            config=config,
            evidence_requirements={
                "semantic_calibrations": {
                    "semantic": {"report_id": str(run.id), "report_hash": run.report_hash}
                }
            },
        )
        return await profiles.publish(workspace_id=workspace, version_id=version.id)

    version = await publish()
    assert version.status == "PUBLISHED"
    service = ExperimentService()
    experiment = NS(
        workspace_id=workspace,
        profile_version_id=version.id,
        evaluator_manifest=judge.scoring_manifest,
    )
    await service._admit_profile(session, experiment)
    experiment.evaluator_manifest = default_evaluator_manifest(
        replace(judge.profile, model="wrong")
    )
    with pytest.raises(AgentHubError, match="calibrated"):
        await service._admit_profile(session, experiment)
    config["scorers"][0]["min_score"] = 0.95
    with pytest.raises(AgentHubError, match="calibrated"):
        await publish()
    config["scorers"][0]["min_score"] = 0.8
    for scorer in config["scorers"]:
        scorer["judge_identity_hash"] = "b" * 64
    with pytest.raises(AgentHubError, match="calibrated"):
        await publish()


@pytest.mark.asyncio
async def test_create_experiment_binds_single_judge_then_rejects_substitution():
    _, judge, config = setup()
    config["scorers"][0]["role"] = "DIAGNOSTIC"
    config["scorers"].append({"id": "task", "type": "EXACT_MATCH", "role": "REQUIRED"})
    ws = uuid4()
    version = NS(
        id=uuid4(),
        workspace_id=ws,
        status="PUBLISHED",
        **config,
        profile_hash=profile_config_hash(config),
        quality_threshold=None,
        evidence_requirements={},
        revision=1,
    )
    dataset = NS(id=uuid4(), status="PUBLISHED", content_hash="d" * 64, schema_version="v1")
    db = MagicMock(spec=AsyncSession)
    # Dataset, split size, closed evidence, execution contract, scenario ID, profile.
    db.scalar.side_effect = [dataset, 1, False, False, None, version]
    db.execute.side_effect = [[], [("KNOWLEDGE_QA", False, False)]]
    db.scalars.return_value = []
    service = ExperimentService(NS(get_build_sha=lambda: "a" * 40))
    experiment = await service.create_experiment(
        db,
        context=NS(workspace_id=str(ws), permissions={EVALUATION_MANAGE}, user_id=str(uuid4())),
        name="synthetic",
        description=None,
        dataset_version_id=dataset.id,
        split="DEV",
        purpose="DEVELOPMENT",
        judge_profile=judge.profile,
        profile_version_id=version.id,
        legacy_mode=True,
    )
    assert experiment.evaluator_manifest[KEY] == judge.scoring_manifest[KEY]
    experiment.evaluator_manifest[KEY]["judge_identity_hash"] = "0" * 64
    db.scalar.side_effect = [version]
    with pytest.raises(AgentHubError, match="matching frozen"):
        await service._runtime_binding_spec(db, experiment)


@pytest.mark.asyncio
async def test_grounding_uses_dataset_evidence_and_never_treats_ids_as_references():
    item, judge, config = setup()
    item.category = "FACT_VERIFICATION"
    item.input = {"claim": "actual claim", "evidence": ["source passage"]}
    item.expected = {"label": "SUPPORTS"}
    config = {"scorers": [{**config["scorers"][1], "role": "REQUIRED", "min_score": 0.5}]}
    judge.scoring_manifest = bind_profile_judge(default_evaluator_manifest(judge.profile), config)
    result = await score(item, judge)
    assert "source passage" in judge.client.complete.await_args.kwargs["user_prompt"]
    assert evaluate_profile_case(item, result, config).status == "PASS"
    item.input.pop("evidence")
    item.expected["relevant_chunk_ids"] = ["abc"]
    assert evaluate_profile_case(item, result, config).status == "INCONCLUSIVE"
    assert await score(item, judge) == {}
    judge.client.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_dimension_veto_and_malformed_verdict():
    item, judge, config = setup()
    profile = replace(judge.profile, rubric=STRICT_ANSWER_QUALITY_RUBRIC)
    for scorer in config["scorers"]:
        scorer["judge_identity_hash"] = profile.identity_hash
    config["scorers"][0]["dimension"] = "clarity"
    client = judge.client
    data = json.loads(client.complete.return_value)
    data["veto"] = {check.name: False for check in profile.rubric.veto_checks}
    judge = AnswerQualityJudge(
        profile,
        client,
        scoring_manifest=bind_profile_judge(default_evaluator_manifest(profile), config),
    )
    client.complete.return_value = json.dumps(data)
    assert (
        evaluate_profile_case(item, await score(item, judge), config).outcomes["semantic"].value
        == 1
    )
    data["veto"]["hallucinated_fact"] = True
    config["scorers"][0]["min_score"] = 0
    client.complete.return_value = json.dumps(data)
    vetoed = evaluate_profile_case(item, await score(item, judge), config)
    assert vetoed.status == "FAIL" and vetoed.quality_score == 0
    client.complete.return_value = "invalid"
    assert evaluate_profile_case(item, await score(item, judge), config).status == "INCONCLUSIVE"
