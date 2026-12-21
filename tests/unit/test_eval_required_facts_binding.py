"""Validate the same frozen facts on the driver, metric and offline scoring paths."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.validation import validate_dataset_item
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.evaluation.judge import JUDGE_OBSERVATION_KEY, AnswerQualityJudge
from packages.evaluation.metrics import MetricStatus, evaluate_answer_quality
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.judge_v2 import (
    KEY,
    bind_profile_judge,
    historical_judge_observation,
    judge_value,
)
from tests.unit.test_eval_required_facts_judge import FACTS, PROFILE, REQUEST, _reply


def _raw():
    return dict(
        case_key="example",
        ordinal=0,
        category="KNOWLEDGE_QA",
        split="DEV",
        input={"question": REQUEST.question},
        expected={
            "answer": REQUEST.reference_answer,
            "open_ended": True,
            "citations": ["c1"],
            "required_facts": deepcopy(list(FACTS)),
        },
        source_provenance={"source_kind": "fixture", "source_id": "example"},
        tags=[],
    )


@pytest.mark.parametrize(
    "issue",
    [
        "closed",
        "foreign",
        "colliding",
        "missing",
        "unbound",
        "inapplicable",
        "invalid_tense",
        "excluded",
    ],
)
def test_dataset_rejects_malformed_facts_and_exclusions(issue):
    row = _raw()
    expected = row["expected"]
    facts = expected["required_facts"]
    if issue == "closed":
        expected["open_ended"] = False
    elif issue == "foreign":
        facts[0]["statement"] = "not in the reference"
    elif issue == "colliding":
        facts[1]["id"] = "f1"
    elif issue == "missing":
        expected["required_facts"] = []
    elif issue == "unbound":
        expected["answer"] = None
    elif issue == "inapplicable":
        facts[0]["applicable"] = False
    elif issue == "invalid_tense":
        facts[0]["tense"] = "UNKNOWN"
    else:
        row["source_provenance"]["excluded_document_revision_ids"] = []
    with pytest.raises(AgentHubError) as error:
        validate_dataset_item(row)
    assert error.value.status_code == 422


def _metric(item, obs):
    return evaluate_answer_quality(
        obs, judge_version=PROFILE.evaluator_version, expected=item.expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_scoring", [True, False])
@pytest.mark.parametrize("status", ["MISSING", "SATISFIED"])
async def test_score_and_replay_bind_obligations_without_redispatch(profile_scoring, status):
    item = SimpleNamespace(id=uuid4(), **validate_dataset_item(_raw()))
    specs = [
        dict(type=t, id=t, version="v2", role="QUALITY", judge_identity_hash=PROFILE.identity_hash)
        for t in ("SEMANTIC_JUDGE", "GROUNDEDNESS")
    ]
    config = {"scorers": specs}
    manifest = default_evaluator_manifest(PROFILE)
    if profile_scoring:
        manifest = bind_profile_judge(manifest, config)
    client = AsyncMock()
    client.complete.return_value = json.dumps(_reply(status))
    driver = AgentRuntimeEvaluationDriver(
        None, None, judge=AnswerQualityJudge(PROFILE, client, scoring_manifest=manifest)
    )
    obs = await driver._score_answer(
        item,
        REQUEST.answer,
        dict(observed_agent_status="SUCCEEDED", output_hash=canonical_json_hash(REQUEST.answer)),
    )
    assert (KEY in obs) is profile_scoring
    assert "No payment" not in json.dumps(obs)
    metric = _metric(item, obs)
    value = 0 if status == "MISSING" else 1
    assert metric.value == value
    assert metric.details["fact_counts"] == {status: 1, "NOT_APPLICABLE": 1}
    assert _metric(item, {}).status == MetricStatus.NOT_AVAILABLE

    async def project(case, observation):
        hist = await historical_judge_observation(case, observation, manifest, config)
        return [judge_value(spec, case, hist) for spec in specs]

    assert await project(item, obs) == [value, value]
    altered = deepcopy(item)
    altered.expected["required_facts"][0]["tense"] = "PRESENT"
    assert _metric(altered, obs).status == MetricStatus.NOT_AVAILABLE
    assert await project(altered, obs) == [None, None]
    assert await project(item, dict(obs, output_hash=canonical_json_hash("other"))) == [None, None]
    changed = deepcopy(obs)
    changed[JUDGE_OBSERVATION_KEY]["fact_checks"]["F1"] = "CONTRADICTED"
    assert _metric(item, changed).status == MetricStatus.NOT_AVAILABLE
    assert await project(item, changed) == [None, None]
    dropped = deepcopy(obs)
    del dropped[JUDGE_OBSERVATION_KEY]["fact_checks"]
    assert _metric(item, dropped).status == MetricStatus.NOT_AVAILABLE
    assert await project(item, dropped) == [None, None]
    assert client.complete.await_count == 1
