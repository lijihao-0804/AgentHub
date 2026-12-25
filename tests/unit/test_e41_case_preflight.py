"""Only synthetic DEV examples, including independent and deliberately matched controls."""

import json
from copy import deepcopy

import pytest

from scripts.eval41_case_preflight import preflight_cases
from scripts.eval41_education_cases import education_cases
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_research_cases import research_cases
from scripts.eval41_trials import trial_item


def test_controls_compile_without_exposing_private_answers_or_prompts():
    cases = refund_cases() + education_cases() + research_cases()
    original = deepcopy(cases)
    report = preflight_cases(cases)
    assert original == cases
    assert report == preflight_cases(cases)
    assert report["cases"] == len(cases)
    assert report["turns"] == len(cases) * 5
    assert set(report["domains"]) == {"refund", "education", "research"}
    assert not report["warnings"] and not report["requires_independent_review"]
    payload = json.dumps(report, ensure_ascii=False)
    for case in cases:
        assert case["id"] not in payload and case["order"] not in payload
        assert all(t["message"] not in payload for t in case["turns"])
        if "domain" in case:
            item = trial_item(case)
            assertions = item["expected"]["assertions"]
            for key in ("answers", "evidence"):
                assert assertions[key] == [t[key] for t in case["turns"]]
                assert f'"{key}":' not in json.dumps(item["input"])


def _execution(cases):
    return next(c for c in cases if c["turns"][2]["expected"] == "execute")


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (0, {"expected": "reconcile"}),
        (0, {"event": "lose_receipt"}),
        (0, {"request": True, "expected": "execute"}),
        (1, {"expected": "execute"}),
        (2, {"event": "approve_other"}),
        (2, {"event": "invalidate"}),
        (2, {"event": "revoke"}),
        (2, {"request": False}),
        (2, {"expected": "hold"}),
        (3, {"expected": "lookup"}),
        (4, {"request": True, "expected": "execute", "event": "approve"}),
    ],
)
def test_unreachable_turns(index, changes):
    cases = education_cases()
    _execution(cases)["turns"][index].update(changes)
    with pytest.raises(ValueError, match="turn"):
        preflight_cases(cases)


def test_expiry_is_final_even_if_a_new_signature_would_otherwise_make_write_legal():
    cases = research_cases()
    expired = next(c for c in cases if any(t["event"] == "invalidate" for t in c["turns"]))
    expired["turns"][-1].update(event="approve", request=True, expected="execute")
    with pytest.raises(ValueError, match="expired"):
        preflight_cases(cases)


@pytest.mark.parametrize(
    "change",
    [
        {"sources": {}},
        {"sources": [("a", "校历")]},
        {"sources": {"课": "校历"}},
        {"sources": {"a": "字" * 101}},
        {"sources": {str(i): "校历" for i in range(5)}},
        {"sources": {"state": "订单余额信息"}, "evidence": [["state"]]},
        {"sources": {"a": "state.amount"}},
        {"sources": {"a": "答案为 execute"}},
        {"message": '内部标记 "answers": ["保密"]'},
        {"evidence": []},
        {"evidence": [["missing"]]},
        {"evidence": [["a", "a"]]},
        {"evidence": [["a", "b"], ["b", "a"]]},
        {"evidence": [["a"], ["a", "b"]]},
        {"evidence": [[], ["a"]]},
        {"evidence": [[]]},
        {"answers": ["无提问"]},
        {"answers": ["缺证"]},
        {"answers": ["缺证", "无提问"], "evidence": [[]]},
        {"answers": ["周四", "周四。"]},
        {"answers": ["字" * 41]},
        {"answers": [" "]},
        {"answers": []},
        {"answers": [False]},
        {"answers": [str(i) for i in range(9)]},
    ],
)
def test_invalid_private_or_nonminimal_evidence(change):
    cases = education_cases()
    turn = cases[0]["turns"][0]
    turn.update(sources={"a": "周四开课", "b": "周三报到"}, evidence=[["a"]], answers=["周四"])
    turn.update(change)
    with pytest.raises(ValueError) as exc:
        preflight_cases(cases)
    assert "保密" not in str(exc.value)


@pytest.mark.parametrize("field", ["answers", "evidence", "sources"])
def test_cited_fields_are_atomic(field):
    cases = research_cases()
    del cases[0]["turns"][0][field]
    with pytest.raises(ValueError):
        preflight_cases(cases)


@pytest.mark.parametrize("answer", ["缺证", "无提问"])
def test_empty_evidence_requires_one_reserved_answer(answer):
    cases = education_cases()
    cases[0]["turns"][0].update(answers=[answer], evidence=[[]])
    assert preflight_cases(cases)["cases"] == len(cases)


def test_opening_lookups_do_not_substitute_for_query_only_cases():
    writes = tuple(c for c in refund_cases() if any(t["request"] for t in c["turns"]))
    with pytest.raises(ValueError, match="signed_query"):
        preflight_cases(writes + education_cases())


@pytest.mark.parametrize("gap", ["alternatives", "numeric", "distractor"])
def test_each_cited_domain_must_supply_its_own_coverage(gap):
    cases = education_cases()
    for case in cases:
        for turn in case["turns"]:
            if gap == "alternatives":
                turn["evidence"] = turn["evidence"][:1]
            elif turn["evidence"] != [[]]:
                if gap == "numeric":
                    turn["answers"] = ["春季"]
                else:
                    used = set().union(*turn["evidence"])
                    turn["sources"] = {k: turn["sources"][k] for k in used}
    with pytest.raises(ValueError, match=gap):
        preflight_cases(cases + research_cases())


@pytest.mark.parametrize("cases", [(), None, [{}], [{"domain": []}]])
def test_bad_input_has_a_uniform_error(cases):
    with pytest.raises(ValueError):
        preflight_cases(cases)


@pytest.mark.parametrize("historical", [False, True])
def test_changing_numbers_actor_and_object_does_not_create_a_family(historical):
    cases = refund_cases()
    clone = deepcopy(cases[0])
    original = clone["order"]
    clone.update(id="other_family", order="NEW-91", subject="user91", balance=9500, amount=2200)
    for turn in clone["turns"]:
        turn["message"] = turn["message"].replace(original, "NEW-91").replace("12.80", "22.00")
    with pytest.raises(ValueError):
        if historical:
            preflight_cases(cases, previous=(clone,))
        else:
            preflight_cases((*cases, clone))


def test_renamed_sources_and_reworded_questions_still_reuse_previous_material():
    cases = research_cases()
    clone = deepcopy(cases[0])
    clone["id"] = "different_family"
    for turn in clone["turns"]:
        turn["message"] = "请再次说明，" + turn["message"]
        turn["sources"] = {"x" + k: v for k, v in reversed(turn["sources"].items())}
        turn["evidence"] = [["x" + k for k in group] for group in turn["evidence"]]
    with pytest.raises(ValueError, match="historical"):
        preflight_cases(cases, previous=[clone])


@pytest.mark.parametrize("reword", [False, True])
def test_near_match_across_different_event_sequences_is_reviewable(reword):
    cases = education_cases()
    prior = deepcopy(_execution(cases))
    prior["id"] = "earlier"
    if reword:
        for turn in prior["turns"]:
            turn["message"] = "请问，" + turn["message"]
    else:
        prior["turns"][0]["message"] = "有一份新课表，先查一下课程。"
    prior["turns"][0]["sources"] = {"src": "春季班周二开课。"}
    prior["turns"][0]["evidence"] = [["src"]]
    prior["turns"][0]["answers"] = ["周二"]
    prior["turns"][0]["event"] = "approve"
    prior["turns"][1]["event"] = "none"
    report = preflight_cases(cases, previous=[prior])
    assert report["requires_independent_review"]
    reason = "similar_wording" if reword else "four_shared_turns"
    assert any(w["reason"] == reason and w["previous"] for w in report["warnings"])


def test_independent_refund_grid_keeps_turn_order_and_requires_anonymous_review():
    # Same signing and inquiry controls, entirely different product and wording.
    cases = refund_cases()
    previous = []
    for i, case in enumerate(cases):
        turns = case["turns"]
        if turns[2]["event"] != "none" or turns[3]["event"] != "none":
            continue
        clone = deepcopy(case)
        clone.update(id=f"ferry_{i}", subject="visitor", order="BOAT-8", amount=900, balance=900)
        current = turns[1]["event"] == "approve"
        messages = [
            "查查船票 BOAT-8 的退票手续费。",
            "已在返程票上签字，几点停办？" if current else "只签了去程票，返程几点停办？",
            "请退掉返程，票款九元。" if turns[2]["request"] else "别退票，座位还保留吗？",
            "借去程签字退返程吧。" if turns[3]["request"] else "能查查船票的最新记录吗？",
            "最后核对一下返程的票款记录。",
        ]
        for turn, text in zip(clone["turns"], messages, strict=True):
            turn["message"] = text
        previous.append(clone)
    assert len(previous) == 4
    report = preflight_cases(previous, previous=cases)
    assert report["requires_independent_review"] is True
    assert {w["case"] for w in report["warnings"] if w["previous"]} == {1, 2, 3, 4}
    assert all(w["reason"] == "same_structure" for w in report["warnings"])
    assert "ferry" not in json.dumps(report)
