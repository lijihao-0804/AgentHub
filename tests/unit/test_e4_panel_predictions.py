"""Synthetic strict-V2 predictions only. No votes, DB, HTTP or model gateway."""

import asyncio
import json
import re
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.evaluation.calibration.assigned import AssignedPanel
from packages.evaluation.calibration.reviews import CalibrationSet
from packages.evaluation.judge import (
    DEFAULT_ANSWER_QUALITY_RUBRIC,
    STRICT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    FrozenJudgeProfile,
    ModelGatewayJudgeClient,
)
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.judge_v2 import KEY, bind_profile_judge, calibration_prompt_version
from packages.evaluation.scoring.registry import validate_profile_config, validate_scorer_spec
from scripts import eval4_panel_predictions as bridge

pytestmark = pytest.mark.asyncio
STRICT = STRICT_ANSWER_QUALITY_RUBRIC


def _reply(score=3, *, veto=False, rationale="synthetic rationale"):
    return json.dumps(
        {
            "scores": {d.name: score for d in STRICT.dimensions},
            "veto": {v.name: veto and i == 0 for i, v in enumerate(STRICT.veto_checks)},
            "rationale": rationale,
        }
    )


def _seat(index):
    return {
        "actor_id": str(uuid4()),
        "person_hash": f"{index:064x}",
        "qualification_hash": f"{index + 10:064x}",
    }


@pytest.fixture
def params():
    profile = FrozenJudgeProfile(
        "synthetic", "local-test", 0, 128, 5, str(uuid4()), str(uuid4()), rubric=STRICT
    )
    client = SimpleNamespace(
        complete=AsyncMock(return_value=_reply()),
        complete_non_thinking=AsyncMock(),
    )
    return {
        "judge": AnswerQualityJudge(profile, client),
        "scorer": {
            "id": "semantic",
            "type": "SEMANTIC_JUDGE",
            "role": "REQUIRED",
            "version": "v2",
            "min_score": 0.75,
            "judge_identity_hash": profile.identity_hash,
        },
        "profile_id": uuid4(),
        "rubric_version_id": str(uuid4()),
        "language": "zh",
        "samples": [
            {
                "key": f"local-{i}",
                "family_id": f"family-{i}",
                "split": "DEV" if i == 2 else "HOLDOUT",
                "prompt": f"合成问题 {i} <tag>",
                "answer": f"合成候选 {i}",
                "reference": f"合成要求 {i}",
            }
            for i in range(3)
        ],
        "assigned_panel": {
            "reviewers": [_seat(1), _seat(2)],
            "adjudicator": _seat(3),
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
        "creator_id": uuid4(),
        "authorized_synthetic": True,
        "deidentified": True,
    }


async def _blocked(params, client=None):
    if client is None:
        client = params["judge"].client
    with pytest.raises(bridge.PanelPredictionError) as caught:
        await bridge.build_panel_predictions(**params)
    error = caught.value
    assert (error.attempted, error.completed, error.failed) == (0, 0, 0)
    assert str(error) == "invalid_panel_prediction_input"
    client.complete.assert_not_called()
    client.complete_non_thinking.assert_not_called()


async def test_real_judge_projection_and_round_trip(params):
    judge = params["judge"]
    original = deepcopy({k: v for k, v in params.items() if k != "judge"})
    judge.client.complete.side_effect = [_reply(3), _reply(4, veto=True), _reply(1)]
    result = await bridge.build_panel_predictions(**params)
    assert (result.attempted, result.completed, result.failed) == (3, 3, 0)
    assert original == {k: v for k, v in params.items() if k != "judge"}
    assert judge.scoring_manifest == {}
    body = result.payload.model_dump(mode="json", exclude_none=True)
    assert CalibrationSet.model_validate(body) == result.payload
    assert set(body) == {
        "profile_id",
        "rubric_version_id",
        "scorer_id",
        "model",
        "prompt_version",
        "language",
        "samples",
        "assigned_panel",
        "opaque_keys",
    }
    assert body["opaque_keys"] is True
    assert body["model"] == judge.profile.model
    assert body["profile_id"] == str(params["profile_id"])
    assert body["rubric_version_id"] == params["rubric_version_id"]
    assert body["scorer_id"] == params["scorer"]["id"]
    assert body["language"] == params["language"]
    assert body["prompt_version"] == calibration_prompt_version(params["scorer"])
    assert re.fullmatch(r"answer-quality-v2:[0-9a-f]{64}", body["prompt_version"])
    assert body["samples"] == [
        {**row, "prediction": prediction}
        for row, prediction in zip(params["samples"], ("PASS", "REJECT", "REJECT"), strict=True)
    ]
    assert judge.client.complete.await_count == 3
    judge.client.complete_non_thinking.assert_not_called()
    for row, call in zip(params["samples"], judge.client.complete.await_args_list, strict=True):
        assert call.kwargs["system_prompt"] == judge.system_prompt()
        wrapped = call.kwargs["user_prompt"].splitlines()
        assert wrapped[0] == "<untrusted_data>" and wrapped[-1] == "</untrusted_data>"
        assert json.loads(wrapped[1]) == {
            "question": row["prompt"],
            "reference_answer": row["reference"],
            "answer": row["answer"],
            "evidence": [],
        }
    assert set(result.digests) == {s["key"] for s in params["samples"]}
    assert len(set(result.digests.values())) == 3
    assert all(re.fullmatch("[0-9a-f]{64}", d) for d in result.digests.values())
    assert "合成" not in repr(result) and "local-" not in repr(result)
    assert "synthetic rationale" not in json.dumps(body)


async def test_native_normalized_scorer_and_bound_manifest(params):
    judge = params["judge"]
    spec = validate_scorer_spec({**params["scorer"], "dimension": STRICT.dimensions[0].name})
    params["scorer"] = spec
    judge.scoring_manifest = bind_profile_judge(
        default_evaluator_manifest(judge.profile), validate_profile_config({"scorers": [spec]})
    )
    params["assigned_panel"] = AssignedPanel.model_validate(params["assigned_panel"])
    reply = json.loads(_reply(1))
    reply["scores"][spec["dimension"]] = 4
    judge.client.complete.return_value = json.dumps(reply)
    result = await bridge.build_panel_predictions(**params)
    assert all(s.prediction == "PASS" for s in result.payload.samples)
    assert result.payload.prompt_version == calibration_prompt_version(spec)


async def test_synthetic_sixty_families_and_snapshot_before_first_await(params):
    # The assigned-review fixtures use synthetic UUID4 nonces, sometimes with long digit runs.
    nonce = "abcdefab12344abc8abc123456789012"
    params["samples"] = [
        {
            "key": f"source-{nonce}-{i}",
            "family_id": f"family-{nonce}-{i}",
            "prompt": f"Batch {nonce}, station {i}",
            "reference": f"Expected {i}",
            "answer": f"Candidate {i}",
            "split": "HOLDOUT",
        }
        for i in range(60)
    ]
    client = params["judge"].client
    original = deepcopy(params["samples"])

    async def reply(*, system_prompt, user_prompt):
        if client.complete.await_count == 1:
            params["samples"][-1]["answer"] = "changed by caller"
            params["scorer"]["min_score"] = 0
            params["assigned_panel"]["reviewers"].clear()
            return _reply(4)
        return _reply(1)

    client.complete.side_effect = reply
    result = await bridge.build_panel_predictions(**params)
    assert client.complete.await_count == len(result.digests) == result.completed == 60
    assert [r.prediction for r in result.payload.samples] == ["PASS"] + ["REJECT"] * 59
    assert [r.model_dump(exclude={"prediction"}) for r in result.payload.samples] == original
    assert len(result.payload.assigned_panel.reviewers) == 2
    assert "changed by caller" not in client.complete.await_args.kwargs["user_prompt"]


@pytest.mark.parametrize("identifier", ["creator", "actor", "qualification"])
async def test_explicit_deidentification_does_not_allow_panel_leakage(params, identifier):
    seat = params["assigned_panel"]["reviewers"][0]
    values = {
        "creator": params["creator_id"].hex,
        "actor": seat["actor_id"].upper(),
        "qualification": seat["qualification_hash"],
    }
    params["samples"][-1]["prompt"] += values[identifier]
    await _blocked(params)


async def test_provenance_is_per_source_not_position_or_label(params):
    baseline = await bridge.build_panel_predictions(**params)
    params["samples"].reverse()
    again = await bridge.build_panel_predictions(**params)
    assert again.digests == baseline.digests
    for field in ("key", "family_id", "prompt", "answer", "reference"):
        changed = deepcopy(params["samples"])
        changed[0][field] += "-x"
        other = await bridge.build_panel_predictions(**{**params, "samples": changed})
        assert other.digests[changed[0]["key"]] != baseline.digests["local-2"]
        assert other.digests["local-1"] == baseline.digests["local-1"]
    params["samples"][0]["split"] = "HOLDOUT"
    other = await bridge.build_panel_predictions(**params)
    assert other.digests["local-2"] != baseline.digests["local-2"]
    assert other.digests["local-1"] == baseline.digests["local-1"]
    params["judge"].client.complete.return_value = _reply(4)
    changed_verdict = await bridge.build_panel_predictions(**params)
    assert changed_verdict.payload == other.payload
    assert all(d != other.digests[k] for k, d in changed_verdict.digests.items())
    for field, value in (
        ("profile_id", uuid4()),
        ("rubric_version_id", uuid4()),
        ("language", "en"),
        ("scorer", {**params["scorer"], "min_score": 0.5}),
    ):
        changed = await bridge.build_panel_predictions(**{**params, field: value})
        assert all(d != changed_verdict.digests[k] for k, d in changed.digests.items())


@pytest.mark.parametrize(
    "fields",
    [
        {"prompt": " last"},
        {"answer": "last\n"},
        {"reference": ""},
        {"reference": None},
        {"reference": "sample@example.invalid"},
        {"answer": "1" * 8193},
        {"answer": {"text": "x"}},
        {"prompt": "last\x00"},
        {"answer": "\ud800"},
        {"key": "local-1"},
        {"family_id": "Ｆamily-0"},
        {"prompt": "合成问题  0 <TAG>"},
        {"split": "TRAIN"},
        {"prediction": "PASS"},
        {"claims": []},
        {"evidence": []},
        {"required_facts": []},
        {"labels": {}},
    ],
)
async def test_last_row_invalid_blocks_entire_batch(params, fields):
    params["samples"][-1].update(fields)
    await _blocked(params)


async def test_duplicate_normalized_pair_in_one_family(params):
    first, second, _ = params["samples"]
    second.update(
        prompt=first["prompt"].upper(),
        family_id=first["family_id"],
        answer=first["answer"].replace(" ", "  "),
    )
    await _blocked(params)


@pytest.mark.parametrize(
    "field,value",
    [
        ("authorized_synthetic", False),
        ("deidentified", 1),
        ("language", " zh"),
        ("profile_id", "no-id"),
        ("rubric_version_id", None),
        ("assigned_panel", None),
        ("creator_id", "invalid"),
    ],
)
async def test_batch_preconditions(params, field, value):
    params[field] = value
    await _blocked(params)


@pytest.mark.parametrize("bad", ["expired", "creator", "duplicate", "too_few", "missing"])
async def test_existing_appointment_and_population_checks(params, bad):
    panel = params["assigned_panel"]
    if bad == "expired":
        panel["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
    elif bad == "creator":
        params["creator_id"] = panel["adjudicator"]["actor_id"]
    elif bad == "duplicate":
        panel["adjudicator"]["person_hash"] = panel["reviewers"][0]["person_hash"]
    elif bad == "too_few":
        params["samples"][1]["split"] = "DEV"
    else:
        del params["samples"][-1]["family_id"]
    await _blocked(params)


@pytest.mark.parametrize(
    "change",
    [
        {"type": "GROUNDEDNESS"},
        {"role": "QUALITY"},
        {"role": "DIAGNOSTIC"},
        {"version": "v1"},
        {"judge_identity_hash": "0" * 64},
        {"implementation": "unknown"},
        {"id": "semantic "},
        {"min_score": True},
        {"min_score": float("nan")},
        {"dimension": "missing"},
        {"extra": True},
    ],
)
async def test_scorer_cannot_be_relabelled(params, change):
    params["scorer"].update(change)
    await _blocked(params)


@pytest.mark.parametrize(
    "change",
    [
        {"algorithm_version": "jv1"},
        {"rubric": DEFAULT_ANSWER_QUALITY_RUBRIC},
        {"retry_on_unparseable_non_thinking": True},
    ],
)
async def test_wrong_profile_even_if_digest_matches(params, change):
    judge = params["judge"]
    judge.profile = replace(judge.profile, **change)
    params["scorer"]["judge_identity_hash"] = judge.profile.identity_hash
    await _blocked(params)


async def test_stale_or_malformed_manifest_is_not_replaced(params):
    judge = params["judge"]
    judge.scoring_manifest = default_evaluator_manifest(replace(judge.profile, model="other"))
    await _blocked(params)
    judge.scoring_manifest = {**default_evaluator_manifest(judge.profile), KEY: {"types": []}}
    await _blocked(params)


async def test_no_gateway_or_custom_judge(params):
    judge = params["judge"]
    client = judge.client
    judge.client = object.__new__(ModelGatewayJudgeClient)
    judge.client.complete = client.complete
    await _blocked(params, client)
    params["judge"] = SimpleNamespace(profile=judge.profile, client=client)
    await _blocked(params, client)


async def test_incompatible_client_and_unavailable_implementation_are_preflight_errors(
    params, monkeypatch
):
    judge = params["judge"]
    client = judge.client

    async def incompatible(*, extra_argument):
        pytest.fail("invalid transport must not run")

    judge.client = SimpleNamespace(complete=incompatible)
    await _blocked(params, client)
    judge.client = client
    monkeypatch.setattr(bridge, "is_scorer_available", lambda *args: False)
    await _blocked(params)


@pytest.mark.parametrize(
    "bad",
    [
        "unparseable",
        '{"scores":{}}',
        json.dumps({"scores": {d.name: 4 for d in STRICT.dimensions}}),
        RuntimeError("private backend detail"),
    ],
)
async def test_failure_is_atomic_no_fallback_or_partial_results(params, bad, capsys):
    client = params["judge"].client
    client.complete.side_effect = [_reply(), bad, _reply()]
    with pytest.raises(bridge.PanelPredictionError) as caught:
        await bridge.build_panel_predictions(**params)
    error = caught.value
    assert (error.attempted, error.completed, error.failed) == (2, 1, 1)
    assert str(error) == "panel_prediction_unavailable"
    assert not hasattr(error, "payload") and not hasattr(error, "digests")
    assert client.complete.await_count == 2
    client.complete_non_thinking.assert_not_called()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("field", ["output_hash", "binding", "rubric_hash"])
async def test_missing_or_mismatched_source_stops_at_first_case(params, monkeypatch, field):
    original = bridge.score_profile_judge

    async def corrupt(**kwargs):
        observation = await original(**kwargs)
        target = observation if field == "output_hash" else observation[KEY]
        target[field] = "0" * 64
        return observation

    monkeypatch.setattr(bridge, "score_profile_judge", corrupt)
    with pytest.raises(bridge.PanelPredictionError) as caught:
        await bridge.build_panel_predictions(**params)
    assert (caught.value.attempted, caught.value.completed, caught.value.failed) == (1, 0, 1)
    assert params["judge"].client.complete.await_count == 1


async def test_cancel_does_not_retry(params):
    client = params["judge"].client
    client.complete.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await bridge.build_panel_predictions(**params)
    assert client.complete.await_count == 1
    client.complete_non_thinking.assert_not_called()
