"""Exercise the HTTP contract, service, frozen judge and replay without a live database."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects import postgresql

from apps.api.error_handlers import install_error_handlers
from apps.api.routes import evaluation as api
from apps.api.schemas.evaluation import EvaluationDatasetVersionCreateRequest
from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.validation import dataset_content_hash, validate_dataset_item
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.judge import (
    DEFAULT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    JudgeRequest,
    judge_profile_from_manifest,
)
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.scoring.judge_v2 import historical_judge_observation, judge_value
from tests.unit.test_eval_v3_claims_bound import CONFIG, FACT, OBS, PROFILE, REFERENCE, _reply


def _row():
    return dict(
        ordinal=0,
        case_key="demo",
        split="DEV",
        category="KNOWLEDGE_QA",
        tags=[],
        input={"question": "规则？"},
        expected=dict(
            answer=REFERENCE,
            open_ended=True,
            citations=["doc@v1"],
            evidence=[REFERENCE],
            required_facts=[FACT],
        ),
        source_provenance=dict(
            source_kind="fixture",
            source_id="demo",
            evidence_hashes={"doc@v1": canonical_json_hash(REFERENCE)},
        ),
    )


@pytest.mark.parametrize("change", ["hash", "id", "extra", "blank", "closed", "type", "missing"])
def test_evidence_needs_frozen_citation(change):
    row = _row()
    expected = row["expected"]
    if change == "hash":
        expected["evidence"][0] += "edited"
    elif change == "id":
        expected["citations"][0] = "doc@v2"
    elif change == "extra":
        expected["evidence"].append("new")
    elif change == "blank":
        expected["evidence"] = [" "]
        row["source_provenance"]["evidence_hashes"] = {"doc@v1": canonical_json_hash(" ")}
    elif change == "closed":
        expected.pop("required_facts")
        expected["open_ended"] = False
    elif change == "type":
        expected["evidence"] = REFERENCE
    else:
        row["source_provenance"].pop("evidence_hashes")
    with pytest.raises(AgentHubError) as exc:
        validate_dataset_item(row)
    assert exc.value.status_code == 422


@pytest.fixture
def endpoint(monkeypatch):
    workspace, version, model = uuid4(), uuid4(), uuid4()
    dataset = SimpleNamespace(
        id=version,
        status="PUBLISHED",
        schema_version=1,
        content_hash=dataset_content_hash([_row()]),
    )
    context = SimpleNamespace(
        workspace_id=str(workspace), user_id=str(uuid4()), permissions={EVALUATION_MANAGE}
    )

    def add(experiment):
        experiment.id = uuid4()
        experiment.created_at = datetime.now(UTC)

    annotations = [(None, True, True)]
    session = SimpleNamespace(
        annotations=annotations,
        # The final compatibility EXISTS checks case categories, not the judge rubric.
        scalar=AsyncMock(side_effect=[dataset, 1, 1, False, False, None, False]),
        execute=AsyncMock(side_effect=[annotations, [(workspace, version, uuid4())]]),
        add=add,
        commit=AsyncMock(),
    )

    async def freeze(session, context, profile_id):
        if profile_id is None:
            return None
        assert profile_id == model
        return replace(PROFILE, rubric=DEFAULT_ANSWER_QUALITY_RUBRIC)

    service = ExperimentService(SimpleNamespace(get_build_sha=lambda: "a" * 40))
    monkeypatch.setattr(api, "ExperimentService", lambda: service)
    monkeypatch.setattr(api, "_freeze_judge_profile", freeze)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(api.router)
    app.dependency_overrides[api.get_workspace_context] = lambda: context
    app.dependency_overrides[api.get_db_session] = lambda: session
    payload = dict(
        name="claims",
        dataset_version_id=str(version),
        split="DEV",
        purpose="DEVELOPMENT",
        execution_policy_version_id=str(uuid4()),
        judge_model_profile_id=str(model),
        judge_rubric="claim-verification-veto",
    )

    async def post():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(
                f"/api/v1/workspaces/{workspace}/evaluation/experiments", json=payload
            )

    return post, payload, session, dataset


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing", "ensemble", "ineligible"])
async def test_reject_invalid_judge_or_split(endpoint, invalid):
    post, payload, session, dataset = endpoint
    if invalid == "ineligible":
        session.scalar.side_effect = [dataset, 2, 1]
    else:
        payload.pop("judge_model_profile_id")
        if invalid == "ensemble":
            payload["judge_model_profile_ids"] = [str(uuid4()), str(uuid4())]
    response = await post()
    assert response.status_code == (409 if invalid == "ineligible" else 422)
    assert response.json()["error"]["code"] == (
        "EXPERIMENT_EVALUATOR_VERSION_MISMATCH" if invalid == "ineligible" else "VALIDATION_ERROR"
    )
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["SUPPORTED", "CONTRADICTED", "UNKNOWN"])
async def test_http_freeze_metric_and_offline_replay(endpoint, decision):
    post, _, session, dataset = endpoint
    response = await post()
    assert response.status_code == 201, response.text
    session.commit.assert_awaited_once()
    sql = str(session.scalar.await_args_list[2].args[0].compile(dialect=postgresql.dialect()))
    assert "count(" in sql and "jsonb_typeof" in sql and "@>" in sql
    contract = session.scalar.await_args_list[4].args[0].compile(dialect=postgresql.dialect())
    assert "EXISTS" in str(contract) and "execution_contract" in contract.params.values()
    preflight = session.scalar.await_args_list[6].args[0].compile(dialect=postgresql.dialect())
    assert "EXISTS" in str(preflight) and "FACT_VERIFICATION" in preflight.params.values()
    assert response.json()["dataset_content_hash"] == dataset.content_hash
    manifest = response.json()["evaluator_manifest"]
    profile = judge_profile_from_manifest(manifest)
    assert profile == PROFILE
    request = EvaluationDatasetVersionCreateRequest(items=[_row()])
    item = SimpleNamespace(id=uuid4(), **validate_dataset_item(request.items[0].model_dump()))
    answer = REFERENCE if decision == "SUPPORTED" else "可退票。保证当天到账。"
    raw = _reply(JudgeRequest("规则？", answer, REFERENCE, (REFERENCE,), (FACT,)))
    row = raw["claims"][1]
    if decision == "UNKNOWN":
        row["truth"] = dict(status="UNKNOWN", source=None, quote=None)
    else:
        row["truth"]["status"] = decision
    client = AsyncMock()
    client.complete.return_value = json.dumps(raw)
    driver = AgentRuntimeEvaluationDriver(None, None, judge=AnswerQualityJudge(profile, client))
    obs = await driver._score_answer(
        item,
        answer,
        dict(observed_agent_status="SUCCEEDED", output_hash=canonical_json_hash(answer)),
    )
    registry = EvaluatorRegistry().for_manifest(manifest)

    def metric(observation):
        return registry.evaluate(item.category, item.expected, observation)["answer_quality"]

    actual = metric(obs)
    value = {"SUPPORTED": 1, "CONTRADICTED": 0, "UNKNOWN": None}[decision]
    assert actual.value == value
    if value is None:
        assert actual.status == MetricStatus.NOT_AVAILABLE
    else:
        assert actual.details["claim_counts"]["truth"][decision] >= 1
        assert actual.details["fact_counts"] == {"SATISFIED": 1}
    hist = await historical_judge_observation(item, json.loads(json.dumps(obs)), manifest, CONFIG)
    assert [judge_value(spec, item, hist) for spec in CONFIG["scorers"]] == [value, value]
    assert metric(hist) == actual
    for mutation in ("output", "source", "strip", "missing"):
        bad = deepcopy(obs)
        if mutation == "output":
            bad["output_hash"] = "a" * 64
        elif mutation == "source":
            bad[OBS]["claim_result"]["rows"][0]["truth"]["start"] = 1
        elif mutation == "strip":
            bad[OBS].pop("claim_result")
            bad[OBS]["rubric_id"] = "answer-quality"
        else:
            bad.pop(OBS)
        assert metric(bad).status == MetricStatus.NOT_AVAILABLE
    client.complete.assert_awaited_once()


@pytest.mark.asyncio
async def test_independent_counterevidence_and_replay_without_required_facts(endpoint):
    post, _, session, dataset = endpoint
    row = _row()
    row["expected"].pop("required_facts")
    source = "可退票。保证当天到账。"
    row["expected"]["evidence"] = [source]
    row["source_provenance"]["evidence_hashes"] = {"doc@v1": canonical_json_hash(source)}
    dataset.content_hash = dataset_content_hash([row])
    session.annotations.clear()
    response = await post()
    assert response.status_code == 201
    manifest = response.json()["evaluator_manifest"]
    item = SimpleNamespace(id=uuid4(), **validate_dataset_item(row))
    raw = _reply(JudgeRequest("规则？", REFERENCE, REFERENCE, (source,)))
    raw["claims"][1]["grounding"].update(status="CONTRADICTED", quote="保证当天到账。")
    client = AsyncMock()
    client.complete.return_value = json.dumps(raw)
    driver = AgentRuntimeEvaluationDriver(
        None, None, judge=AnswerQualityJudge(judge_profile_from_manifest(manifest), client)
    )
    obs = await driver._score_answer(
        item,
        REFERENCE,
        dict(observed_agent_status="SUCCEEDED", output_hash=canonical_json_hash(REFERENCE)),
    )
    assert obs[OBS]["veto_triggered"] == ["claim_contradicted"]
    registry = EvaluatorRegistry().for_manifest(manifest)
    metric = registry.evaluate(item.category, item.expected, obs)["answer_quality"]
    assert metric.value == 0
    assert metric.details["claim_counts"] == {
        "truth": {"SUPPORTED": 2},
        "grounding": {"SUPPORTED": 1, "CONTRADICTED": 1},
    }
    hist = await historical_judge_observation(item, obs, manifest, CONFIG)
    assert judge_value(CONFIG["scorers"][0], item, hist) == 0
    item.expected["citations"] = ["doc@v2"]
    assert judge_value(CONFIG["scorers"][0], item, hist) is None
    item.expected["evidence"] = [REFERENCE]
    assert registry.evaluate(item.category, item.expected, obs)["answer_quality"].value is None
    client.complete.assert_awaited_once()
