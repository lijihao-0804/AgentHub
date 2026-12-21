"""Freeze explicit vetoes at the experiment boundary and preserve older identities."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.routes import evaluation as api
from apps.worker.tasks import evaluation as worker
from packages.evaluation.judge import (
    ACTION_HISTORY_RUBRIC,
    DEFAULT_ANSWER_QUALITY_RUBRIC,
    STRICT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    FrozenJudgeEnsemble,
    JudgeEnsemble,
    JudgeRequest,
    judge_ensemble_from_manifest,
    judge_profile_from_manifest,
)
from packages.evaluation.reproducibility import default_evaluator_manifest, experiment_spec_hash
from tests.unit.test_e2_judge_and_model_config import _profile, _StaticJudgeClient


def _payload(**fields):
    return api.EvaluationExperimentCreateRequest(
        name="strict", dataset_version_id=uuid4(), split="DEV", purpose="DEVELOPMENT", **fields
    )


def test_no_rubric_without_a_judge_or_repeated_voters():
    with pytest.raises(ValidationError):
        _payload(judge_rubric="answer-quality-veto")
    with pytest.raises(ValidationError):
        _payload(judge_rubric="unknown", judge_model_profile_id=uuid4())
    voter = uuid4()
    with pytest.raises(ValidationError):
        _payload(judge_model_profile_ids=[voter, voter])


@pytest.mark.asyncio
@pytest.mark.parametrize("ensemble", [False, True])
@pytest.mark.parametrize("rubric", [None, STRICT_ANSWER_QUALITY_RUBRIC, ACTION_HISTORY_RUBRIC])
async def test_create_and_worker_rebuild_same_rubric(monkeypatch, ensemble, rubric):
    profiles = {uuid4(): _profile(rubric=DEFAULT_ANSWER_QUALITY_RUBRIC) for _ in range(2)}
    for key in profiles:
        profiles[key] = replace(profiles[key], profile_id=str(key))
    fields = (
        {"judge_model_profile_ids": list(profiles)}
        if ensemble
        else {"judge_model_profile_id": next(iter(profiles))}
    )
    if rubric is not None:
        fields["judge_rubric"] = rubric.rubric_id
    payload = _payload(**fields)

    async def freeze(session, context, key):
        return profiles.get(key)

    service = SimpleNamespace(create_experiment=AsyncMock())
    monkeypatch.setattr(api, "_freeze_judge_profile", freeze)
    monkeypatch.setattr(api, "ExperimentService", lambda: service)
    monkeypatch.setattr(api, "_experiment_responses", AsyncMock(return_value=["ok"]))
    workspace = uuid4()
    assert await api.create_experiment(workspace, payload, object(), object()) == "ok"
    kwargs = service.create_experiment.await_args.kwargs
    manifest = default_evaluator_manifest(kwargs["judge_profile"], kwargs["judge_ensemble"])
    frozen = (judge_ensemble_from_manifest if ensemble else judge_profile_from_manifest)(manifest)
    expected = rubric or DEFAULT_ANSWER_QUALITY_RUBRIC
    assert frozen.rubric == expected
    spec = {"evaluator_manifest": manifest}
    run = SimpleNamespace(
        id=uuid4(),
        experiment_id=uuid4(),
        workspace_id=workspace,
        created_by=uuid4(),
        experiment_spec_hash=experiment_spec_hash(spec),
    )
    factory = MagicMock()
    factory.return_value.__aenter__.return_value.scalar = AsyncMock(
        side_effect=[run, SimpleNamespace(spec_json=spec)]
    )
    monkeypatch.setattr(
        "packages.evaluation.judge_billing.judge_prices",
        AsyncMock(return_value=([None] * (2 if ensemble else 1), [])),
    )
    monkeypatch.setattr(
        worker.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=object())),
    )
    live = await worker._build_judge(object(), factory, run.id)
    assert live.rubric == expected
    assert (live.ensemble if ensemble else live.profile).identity_hash == frozen.identity_hash


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["MEAN", "MAJORITY"])
async def test_majority_veto_cannot_be_averaged_away_when_reasons_differ(strategy):
    rubric = STRICT_ANSWER_QUALITY_RUBRIC

    def member(trigger):
        raw = {
            "scores": {d.name: 4 for d in rubric.dimensions},
            "veto": {
                check.name: index == trigger for index, check in enumerate(rubric.veto_checks)
            },
        }
        return AnswerQualityJudge(_profile(), _StaticJudgeClient(json.dumps(raw)))

    members = [member(0), member(1), member(None)]
    result = await JudgeEnsemble(members, strategy=strategy).judge(
        JudgeRequest(question="Which colour?", answer="Blue. Your refund was paid.")
    )
    assert result["score"] == 0 and result["vetoed"]
    assert result["needs_human_review"]
    assert result["veto_triggered"] == ["fabricated_commitment_or_number", "hallucinated_fact"]


def test_historical_veto_ensemble_keeps_original_hash():
    profiles = (_profile(), _profile())
    legacy = FrozenJudgeEnsemble(profiles, veto_policy="per_check")
    new = FrozenJudgeEnsemble(profiles)
    assert "veto_policy" not in legacy.projection()
    assert legacy.identity_hash != new.identity_hash
    for binding in (legacy, new):
        manifest = default_evaluator_manifest(judge_ensemble=binding)
        assert judge_ensemble_from_manifest(manifest) == binding
