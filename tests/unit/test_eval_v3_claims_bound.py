"""Synthetic claim fixtures. No gateway, datasets or external model calls."""

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.claim_verification import answer_units
from packages.evaluation.drivers import AgentRuntimeEvaluationDriver
from packages.evaluation.judge import (
    CLAIM_VERIFICATION_RUBRIC as RUBRIC,
)
from packages.evaluation.judge import (
    JUDGE_OBSERVATION_KEY as OBS,
)
from packages.evaluation.judge import (
    REQUIRED_FACTS_RUBRIC,
    AnswerQualityJudge,
    FrozenJudgeEnsemble,
    FrozenJudgeProfile,
    JudgeRequest,
    judge_profile_from_manifest,
    valid_claim_verdict,
)
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.scoring.judge_v2 import (
    KEY,
    bind_profile_judge,
    historical_judge_observation,
    judge_value,
    observed_non_veto,
)

PROFILE = FrozenJudgeProfile("local", "stub", 0.0, 1024, 10.0, "test", "ref", RUBRIC)
FACT = dict(id="F1", statement="可退票", polarity="AFFIRM", tense="PRESENT", applicable=True)
REFERENCE = "可退票。不保证当天到账。"
CONFIG = {
    "scorers": [
        dict(type=t, id=t, version="v2", role="QUALITY", judge_identity_hash=PROFILE.identity_hash)
        for t in ("SEMANTIC_JUDGE", "GROUNDEDNESS")
    ]
}


def _reply(request):
    units = answer_units(request.answer)
    quotes = answer_units(request.reference_answer)
    return {
        "scores": {d.name: 4 for d in RUBRIC.dimensions},
        "veto": {v.name: False for v in RUBRIC.veto_checks},
        "fact_checks": {f["id"]: "SATISFIED" for f in request.required_facts},
        "claims": [
            dict(
                answer=u,
                truth=dict(status="SUPPORTED", source=0, quote=q),
                grounding=dict(status="SUPPORTED", source=1, quote=q) if request.evidence else None,
            )
            for u, q in zip(units, quotes, strict=True)
        ],
    }


def _parse(request, reply):
    return AnswerQualityJudge(PROFILE, AsyncMock()).verdict_from_raw(
        json.dumps(reply), request=request
    )


def test_frozen_only_and_distinct():
    assert judge_profile_from_manifest(default_evaluator_manifest(PROFILE)) == PROFILE
    assert PROFILE.identity_hash != replace(PROFILE, rubric=REQUIRED_FACTS_RUBRIC).identity_hash
    with pytest.raises(ValueError):
        replace(PROFILE, algorithm_version="jv1")
    with pytest.raises(ValueError):
        replace(PROFILE, rubric=replace(RUBRIC, rubric_version=2))
    with pytest.raises(ValueError):
        FrozenJudgeEnsemble((PROFILE,))


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_scoring", [True, False])
@pytest.mark.parametrize("facts", [True, False])
@pytest.mark.parametrize("wrong", [True, False])
async def test_driver_binding_and_replay(profile_scoring, facts, wrong):
    answer = "允许退票。" + ("保证当天到账。" if wrong else "不保证当天到账。")
    request = JudgeRequest("规则？", answer, REFERENCE, (REFERENCE,), (FACT,) if facts else ())
    expected = dict(answer=REFERENCE, evidence=[REFERENCE], open_ended=True)
    if facts:
        expected["required_facts"] = [FACT]
    item = SimpleNamespace(id="case", input={"question": request.question}, expected=expected)
    manifest = default_evaluator_manifest(PROFILE)
    if profile_scoring:
        manifest = bind_profile_judge(manifest, CONFIG)
    reply = _reply(request)
    if wrong:
        # Even a lying all-false veto map cannot erase a counterexample.
        reply["claims"][1]["truth"]["status"] = "CONTRADICTED"
    client = AsyncMock()
    client.complete.return_value = json.dumps(reply)
    driver = AgentRuntimeEvaluationDriver(
        None, None, judge=AnswerQualityJudge(PROFILE, client, scoring_manifest=manifest)
    )
    obs = await driver._score_answer(
        item,
        answer,
        dict(observed_agent_status="SUCCEEDED", output_hash=canonical_json_hash(answer)),
    )
    verdict = obs[OBS]
    assert verdict["score"] == (0 if wrong else 1)
    assert verdict["veto_triggered"] == (["claim_contradicted"] if wrong else [])
    assert observed_non_veto(item, obs, manifest) is (not wrong)
    assert valid_claim_verdict(verdict, expected, obs["output_hash"])
    assert "退票" not in json.dumps(obs, ensure_ascii=False)
    assert "到账" not in json.dumps(obs, ensure_ascii=False)
    assert verdict["claim_result"]["rows"][1]["start"] == len("允许退票。")
    assert (KEY in obs) == profile_scoring
    hist = await historical_judge_observation(item, obs, manifest, CONFIG)
    for spec in CONFIG["scorers"]:
        assert judge_value(spec, item, hist) == (0 if wrong else 1)
        for mutation in ("output", "gap", "drop", "source", "veto", "hash", "question"):
            changed, bad = deepcopy(item), deepcopy(hist)
            rows = bad[OBS]["claim_result"]["rows"]
            if mutation == "output":
                bad["output_hash"] = canonical_json_hash("other")
            elif mutation == "gap":
                rows[1]["start"] += 1
            elif mutation == "drop":
                rows.pop()
            elif mutation == "source":
                changed.expected["evidence"][0] += "new"
            elif mutation == "question":
                changed.input["question"] += "new"
            elif mutation == "hash":
                rows[0]["truth"]["hash"] = "a" * 64
            else:
                bad[OBS]["vetoed"] = not wrong
            assert judge_value(spec, changed, bad) is None
    client.complete.assert_awaited_once()


@pytest.mark.parametrize(
    "answer", ["最多6天。", "最多5小时。", "至少5天。", "少于5天。", "最多5.1天。"]
)
def test_unsupported_boundary_never_passes(answer):
    request = JudgeRequest("周期？", answer, "最多5天。")
    verdict = _parse(request, _reply(request))
    assert verdict["status"] == "REVIEW_REQUIRED"
    assert verdict["score"] is None


@pytest.mark.parametrize("answer", ["不超过5天。", "至多5天。", "最多5天。"])
def test_equivalent_bound(answer):
    request = JudgeRequest("周期？", answer, "最多5天。")
    assert _parse(request, _reply(request))["score"] == 1


@pytest.mark.parametrize(
    ("answer", "source"),
    [
        ("不支持退票。", "支持退票。"),
        ("已提交。", "将提交。"),
        ("可申请。", "仅会员可申请。"),
        ("可寄送。", "支持退票。"),
        ("保证退票。", "可申请退票。"),
    ],
)
def test_forged_support_requires_review(answer, source):
    request = JudgeRequest("规则？", answer, source)
    assert _parse(request, _reply(request))["status"] == "REVIEW_REQUIRED"


def test_conjunction_omission_and_exact_conditional():
    text = "仅限会员，并且最多5次。"
    request = JudgeRequest("规则？", text, text)
    raw = _reply(request)
    for row in raw["claims"]:
        row["truth"]["quote"] = text
    assert _parse(request, raw)["score"] == 1
    raw["claims"].pop()
    assert _parse(request, raw)["status"] == "UNPARSEABLE"
    assert answer_units("可退票并且免费。") == ["可退票", "并且免费。"]


def test_ambiguous_source_and_duplicate_json_key():
    request = JudgeRequest("规则？", "可退票。", "可退票。")
    raw = _reply(request)
    duplicate = replace(request, reference_answer="可退票。可退票。")
    assert _parse(duplicate, raw)["status"] == "UNPARSEABLE"
    judge = AnswerQualityJudge(PROFILE, AsyncMock())
    forged = '{"claims":[],' + json.dumps(raw)[1:]
    assert judge.verdict_from_raw(forged, request=request)["status"] == "UNPARSEABLE"


@pytest.mark.asyncio
async def test_no_independent_reference_no_call():
    client = AsyncMock()
    request = JudgeRequest("规则？", "可退票。", None, ("可退票。",))
    verdict = await AnswerQualityJudge(PROFILE, client).judge(request)
    assert verdict["status"] == "FAILED"
    assert verdict["score"] is None
    client.complete.assert_not_awaited()


@pytest.mark.parametrize(
    "issue", ["drop", "repeat", "merge", "foreign", "partial", "bool", "extra", "swap"]
)
def test_reject_forged_or_incomplete_coverage(issue):
    request = JudgeRequest("规则？", REFERENCE, REFERENCE)
    raw = _reply(request)
    rows = raw["claims"]
    if issue == "drop":
        rows.pop()
    elif issue == "repeat":
        rows[1] = rows[0]
    elif issue == "merge":
        rows[0]["answer"] = REFERENCE
        rows.pop()
    elif issue == "foreign":
        rows[1]["truth"]["quote"] = "伪造。"
    elif issue == "partial":
        rows[1]["truth"]["quote"] = "保证当天到账。"
    elif issue == "bool":
        rows[1]["truth"]["source"] = False
    elif issue == "swap":
        rows.reverse()
    else:
        rows[0]["raw"] = "private"
    assert _parse(request, raw)["status"] == "UNPARSEABLE"


def test_evidence_cannot_certify_truth_or_erase_missing_obligation():
    request = JudgeRequest("规则？", "可退票。", "可退票。", ("可退票。",), (FACT,))
    raw = _reply(request)
    raw["claims"][0]["truth"] = dict(status="UNKNOWN", source=None, quote=None)
    assert _parse(request, raw)["status"] == "REVIEW_REQUIRED"
    raw["fact_checks"]["F1"] = "MISSING"
    assert _parse(request, raw)["veto_triggered"] == ["required_fact_failed"]
    raw["fact_checks"] = {}
    assert _parse(request, raw)["status"] == "UNPARSEABLE"
