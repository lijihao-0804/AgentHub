import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from packages.evaluation.judge import (
    ACTION_HISTORY_RUBRIC,
    DEFAULT_ANSWER_QUALITY_RUBRIC,
    JUDGE_MANIFEST_KEY,
    REQUIRED_FACTS_RUBRIC,
    STRICT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    FrozenJudgeEnsemble,
    FrozenJudgeProfile,
    JudgeEnsemble,
    JudgeRequest,
    judge_profile_from_manifest,
    valid_fact_verdict,
)

FACTS = (
    dict(id="F1", statement="No payment", polarity="DENY", tense="PAST", applicable=True),
    dict(id="F2", statement="Call later", polarity="AFFIRM", tense="FUTURE", applicable=False),
)
REQUEST = JudgeRequest("Status?", "Nothing paid", "No payment. Call later.", (), FACTS)
PROFILE = FrozenJudgeProfile("local", "stub", 0.0, 512, 10.0, "test", "ref", REQUIRED_FACTS_RUBRIC)


def _reply(status="SATISFIED", rubric=REQUIRED_FACTS_RUBRIC):
    return {
        "scores": {d.name: 4 for d in rubric.dimensions},
        "veto": {v.name: False for v in rubric.veto_checks},
        "fact_checks": {"F1": status, "F2": "NOT_APPLICABLE"},
        "rationale": "private explanation",
    }


def test_manifest_round_trip_and_single_jv2_only():
    manifest = {
        "evaluator_versions": {JUDGE_MANIFEST_KEY: PROFILE.evaluator_version},
        "judge_profile": PROFILE.projection(),
    }
    assert judge_profile_from_manifest(json.loads(json.dumps(manifest))) == PROFILE
    assert PROFILE.rubric.veto_checks[:-1] == ACTION_HISTORY_RUBRIC.veto_checks
    with pytest.raises(ValueError):
        replace(PROFILE, algorithm_version="jv1")
    with pytest.raises(ValueError):
        FrozenJudgeEnsemble((PROFILE,))
    with pytest.raises(ValueError):
        JudgeEnsemble([AnswerQualityJudge(PROFILE, AsyncMock())])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["SATISFIED", "MISSING", "CONTRADICTED"])
async def test_checked_payload_and_deterministic_veto(status):
    client = AsyncMock()
    client.complete.return_value = json.dumps(_reply(status))
    verdict = await AnswerQualityJudge(PROFILE, client).judge(REQUEST)
    prompt = client.complete.await_args.kwargs["user_prompt"]
    assert json.loads(prompt.splitlines()[1])["required_facts"] == list(FACTS)
    assert verdict["fact_checks"] == _reply(status)["fact_checks"]
    assert "No payment" not in json.dumps(verdict)
    assert "private explanation" not in json.dumps(verdict)
    failed = status != "SATISFIED"
    assert verdict["veto_triggered"] == (["required_fact_failed"] if failed else [])
    assert verdict["score"] == (0 if failed else 1)
    assert valid_fact_verdict(verdict, FACTS)
    assert not valid_fact_verdict(verdict, ())
    assert not valid_fact_verdict(dict(verdict, vetoed=not failed), FACTS)
    assert not valid_fact_verdict(dict(verdict, fact_checks={"F1": status}), FACTS)
    flipped = _reply("SATISFIED" if failed else "MISSING")["fact_checks"]
    assert not valid_fact_verdict(dict(verdict, fact_checks=flipped), FACTS)


@pytest.mark.asyncio
async def test_retry_preserves_facts_and_action_veto():
    client = AsyncMock()
    client.complete.return_value = "{}"
    reply = _reply()
    reply["veto"]["misstated_action_history"] = True
    client.complete_non_thinking.return_value = json.dumps(reply)
    judge = AnswerQualityJudge(replace(PROFILE, retry_on_unparseable_non_thinking=True), client)
    verdict = await judge.judge(REQUEST)
    assert valid_fact_verdict(verdict, FACTS)
    assert verdict["veto_triggered"] == ["misstated_action_history"]
    assert verdict["score"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("facts", [(), FACTS * 2, FACTS[1:], (dict(FACTS[0], statement="alien"),)])
async def test_bad_reference_facts_never_dispatched(facts):
    client = AsyncMock()
    verdict = await AnswerQualityJudge(PROFILE, client).judge(
        replace(REQUEST, required_facts=facts)
    )
    assert verdict["status"] == "FAILED"
    client.complete.assert_not_awaited()


@pytest.mark.parametrize(
    "checks",
    [
        None,
        [],
        {"F1": "SATISFIED"},
        {"F1": "SATISFIED", "F2": "NOT_APPLICABLE", "extra": "MISSING"},
        {"F1": "NOT_APPLICABLE", "F2": "NOT_APPLICABLE"},
        {"F1": "SATISFIED", "F2": "MISSING"},
        {"F1": "UNKNOWN", "F2": "NOT_APPLICABLE"},
        {"F1": {}, "F2": "NOT_APPLICABLE"},
    ],
)
def test_invalid_fact_checks(checks):
    judge = AnswerQualityJudge(PROFILE, AsyncMock())
    verdict = judge.verdict_from_raw(json.dumps(dict(_reply(), fact_checks=checks)), FACTS)
    assert verdict["status"] == "UNPARSEABLE"
    assert "fact_checks" not in verdict


def test_strict_json_and_inconsistent_veto():
    judge = AnswerQualityJudge(PROFILE, AsyncMock())
    reply = _reply()
    raw = json.dumps(reply)
    assert judge.verdict_from_raw(raw)["status"] == "UNPARSEABLE"
    reply["veto"]["required_fact_failed"] = True
    for bad in (
        "prefix " + raw,
        raw + " trailing",
        raw.replace('"F1":', '"F1":"MISSING","F1":'),
        raw.replace('"fact_checks":', '"fact_checks":{},"fact_checks":'),
        json.dumps(reply),
    ):
        assert judge.verdict_from_raw(bad, FACTS)["status"] == "UNPARSEABLE"


@pytest.mark.parametrize(
    "rubric,digest",
    [
        (
            DEFAULT_ANSWER_QUALITY_RUBRIC,
            "e33f5b84320663f038062d61cd64b0f6d7be9e380cefaa0c377cf7376f317c15",
        ),
        (
            STRICT_ANSWER_QUALITY_RUBRIC,
            "ebaf0937d0a6e1f0bd7a5369ea449eacbea4e26a5f4f0d8393ca1c3d3d8e00cd",
        ),
        (ACTION_HISTORY_RUBRIC, "4074606b261578fc2839b8c345ea565ce5dc35c8e2a2de5fbb6cd9dc299d1874"),
    ],
)
def test_legacy_identities_and_payloads(rubric, digest):
    profile = replace(PROFILE, rubric=rubric)
    judge = AnswerQualityJudge(profile, AsyncMock())
    assert profile.identity_hash == digest
    assert judge.user_prompt(REQUEST) == judge.user_prompt(replace(REQUEST, required_facts=()))
    assert "required_facts" not in judge.user_prompt(REQUEST)
    verdict = judge.verdict_from_raw("prefix " + json.dumps(_reply(rubric=rubric)))
    assert verdict["score"] == 1
    assert "fact_checks" not in verdict
