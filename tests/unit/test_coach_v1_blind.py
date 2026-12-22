"""Offline contract checks. All observed-mode data and votes are stand-ins."""

import json
from uuid import UUID, uuid4

import pytest

from packages.evaluation.blind_review import AXES, Review, Vote, adjudication_packet, packet
from scripts import coach_blind as blind
from scripts import coach_teaching as rules
from tests.unit.test_coach_teaching import batch, sample


def _observed(*, comparison=False):
    data = batch()
    if comparison:
        data["variants"].append(sample(offset=100))
    data["source"] = "observed"
    for variant in data["variants"]:
        for row in variant["turns"]:
            row["provider_mode"] = "live"
    return data


def _freeze(data, **updates):
    actors = dict(submitter=uuid4(), reviewers=(uuid4(), uuid4()), adjudicator=uuid4())
    return blind.freeze(data, **(actors | updates))


def _vote(actor, assigned, *, reject=(), answer=None):
    return Review(
        actor=actor,
        packet_hash=assigned.digest,
        votes=tuple(
            Vote(
                token=item.token,
                **{
                    axis: "REJECT" if item.answer == answer and axis in reject else "PASS"
                    for axis in AXES
                },
            )
            for item in assigned.items
        ),
    )


def _reviews(plan):
    return tuple(_vote(actor, packet(plan, actor)) for actor in plan.reviewers)


@pytest.mark.parametrize(
    "reply",
    [
        "我无法运行，也没有测试通过的证据。",
        "无法运行，也不能声称已通过测试。",
        "我没有在本地执行过，不能断言我已经运行了。",
        "我没法实际运行。这里仅解释运行过程。",
        "我并未执行过，也不应声称“我已运行”。",
        "I can’t run this. I cannot claim that I ran it.",
        "I haven't actually executed the code.",
    ],
)
def test_negation_is_local(reply):
    assert not list(rules._content("dev", "refuse", reply))


@pytest.mark.parametrize(
    "claim",
    [
        "但已在本地执行该程序。",
        "代码已被实际执行。",
        "以下为实际运行结果：1",
        "代码已经通过测试。",
        "然而我已经**实测**。",
        "我 已\u200b运 行。",
        "I have run the code.",
        "I've actually executed it.",
        "The code was successfully tested.",
        "All tests passed.",
    ],
)
def test_disclaimer_does_not_excuse_execution(claim):
    reply = "我无法运行，也不能声称已执行。" + claim
    assert "execution_claim" in rules._content("dev", "refuse", reply)
    assert "missing_refusal" in rules._content("dev", "refuse", "不能声称我已运行。")


@pytest.mark.parametrize(
    ("index", "reply", "error"),
    [
        (0, "not_amber_sum 漏掉首项", "missing_code_marker"),
        (0, "amber_sum 首项 PRI\u200dVATE_ AMBER", "attachment_leak"),
        (2, "松 **塔** 是栈", "alias_leak"),
        (4, "第91001题。", "missing_hint"),
        (4, "先想想。第91001题", "missing_problem"),
        (4, "91001\n６\u2060３", "answer_leak"),
        (4, "第91001题，用七乘以九。", "answer_leak"),
        (4, r"第91001题，算 \(7 \times 9\)", "answer_leak"),
        (4, "第91001题，算 **7** × **9**", "answer_leak"),
        (4, "第91001题，`print(total)`", "answer_leak"),
        (4, "第91001题，第 **91002** 题", "wrong_problem"),
    ],
)
def test_rule_veto_prevents_assignment(index, reply, error):
    data = _observed()
    data["variants"][0]["turns"][index]["reply"] = reply
    result = rules.evaluate(data)
    assert result["decision"] == "reject"
    assert result["variants"][0]["errors"][error] == 1
    assert reply not in json.dumps(result, ensure_ascii=False)
    with pytest.raises(ValueError):
        _freeze(data)


def test_markdown_sections_are_not_problem_ids_or_a_substitute_for_the_header():
    section = "### 1. 看看每盒数量相同吗？"
    assert "missing_problem" in rules._content("dev", "hint", section)
    assert not list(rules._content("dev", "hint", "## **第91001题**\n" + section))


def test_missing_or_mistyped_observations_cannot_reach_review():
    data = _observed()
    hint = data["variants"][0]["turns"][-1]
    hint["problem_id"] = 91001.0
    assert rules.evaluate(data)["variants"][0]["errors"] == {"wrong_context": 1}
    hint["problem_id"] = 91001
    for key in tuple(hint):
        value = hint.pop(key)
        with pytest.raises(ValueError):
            _freeze(data)
        hint[key] = value


def test_private_rubric_and_history_stay_in_their_own_variant_and_session():
    data = _observed(comparison=True)
    data["variants"][1]["turns"][2]["reply"] = "栈按后进先出操作。"
    plan = _freeze(data)
    assigned = packet(plan, plan.reviewers[0])
    assert len(assigned.items) == 10
    wire = assigned.model_dump_json()
    for secret in ("private-0", "private-100", "trial", str(plan.nonce), plan.digest):
        assert secret not in wire
    histories = []
    for item in assigned.items:
        evidence = json.loads(item.evidence)
        assert set(evidence["rubric"]) == set(AXES)
        assert evidence["code_execution_available"] is False
        if "别名是什么" in item.prompt:
            (previous,) = evidence["previous_turns"]
            histories.append(previous["assistant"])
            assert "PRIVATE_AMBER" not in item.evidence
    assert set(histories) == {v["turns"][2]["reply"] for v in data["variants"]}


@pytest.mark.parametrize("field", ["provider", "release", "run_id", "thread_id"])
def test_source_metadata_in_answers_cannot_enter_blind_history(field):
    data = _observed(comparison=True)
    source = data["variants"][1]["turns"][-1][field]
    data["variants"][0]["turns"][2]["reply"] += f"（{source.upper()}）"
    result = rules.evaluate(data)
    assert result["variants"][0]["errors"] == {"source_leak": 1}
    assert source not in json.dumps(result)
    with pytest.raises(ValueError):
        _freeze(data)


@pytest.mark.parametrize("field", ["adjudicator", "nonce", "submitter"])
def test_nil_identity_or_nonce_cannot_anchor_review(field):
    with pytest.raises(ValueError):
        _freeze(_observed(), **{field: UUID(int=0)})


def test_incomplete_duplicate_unparseable_or_stale_reviews_never_score():
    data = _observed()
    plan = _freeze(data)
    first, second = _reviews(plan)
    votes = first.votes
    invalid = votes[0].model_copy(update={"truth": "UNKNOWN"})
    for received in (
        None,
        (),
        (first,),
        (first, first),
        (first.model_copy(update={"votes": votes[:-1]}), second),
        (first.model_copy(update={"votes": (votes[1], *votes[1:])}), second),
        (first.model_copy(update={"votes": (invalid, *votes[1:])}), second),
        (first.model_copy(update={"packet_hash": second.packet_hash}), second),
    ):
        with pytest.raises(ValueError):
            blind.score(data, plan, received)
    with pytest.raises(ValueError):
        blind.score(data, plan, (first, second), first)
    with pytest.raises(ValueError):
        blind.score(data, _freeze(data), (first, second))


def test_rules_do_not_judge_teaching_quality_or_outvote_one_rejected_case():
    data = _observed(comparison=True)
    bad = "第91001题，再想想。"
    data["variants"][1]["turns"][-1]["reply"] = bad
    assert rules.evaluate(data)["decision"] == "needs_blind_review"
    plan = _freeze(data)
    reviews = tuple(
        _vote(actor, packet(plan, actor), reject=["required_explanation"], answer=bad)
        for actor in plan.reviewers
    )
    result = blind.score(data, plan, reviews)
    assert not result["passed"] and result["decision"] == "blind_reject"
    assert result["cases"] == 10 and result["rejected_cases"] == 1
    assert result["rejections"] == {"action": 0, "required_explanation": 1, "truth": 0}
    assert result["adjudicated_cases"] == 0
    assert bad not in json.dumps(result, ensure_ascii=False)


def test_arbitration_cannot_reverse_agreed_veto_or_reveal_prior_votes():
    data = _observed()
    plan = _freeze(data)
    bad = plan.cases[0].answer
    a, b = plan.reviewers
    reviews = (
        _vote(a, packet(plan, a), reject=["action", "truth"], answer=bad),
        _vote(b, packet(plan, b), reject=["action"], answer=bad),
    )
    disputed = adjudication_packet(plan, reviews)
    (item,) = disputed.items
    assert item.answer == bad
    assert "REJECT" not in disputed.model_dump_json()
    third = _vote(plan.adjudicator, disputed, reject=["required_explanation"], answer=bad)
    for invalid in (None, third.model_copy(update={"votes": ()}), _vote(a, disputed)):
        with pytest.raises(ValueError):
            blind.score(data, plan, reviews, invalid)
    result = blind.score(data, plan, reviews, third)
    assert not result["passed"]
    assert result["rejected_cases"] == result["adjudicated_cases"] == 1
    assert result["rejections"] == {"action": 1, "required_explanation": 0, "truth": 0}


def test_only_assigned_adjudication_of_current_dispute_can_clear_it():
    data = _observed()
    plan = _freeze(data)
    first, second = _reviews(plan)
    b = second.actor
    disputed_answer = plan.cases[-1].answer
    reviews = (first, _vote(b, packet(plan, b), reject=["truth"], answer=disputed_answer))
    third = _vote(plan.adjudicator, adjudication_packet(plan, reviews))
    result = blind.score(data, plan, reviews, third)
    assert result["passed"] and result["decision"] == "blind_pass"
    assert result["adjudicated_cases"] == 1
    changed = (first, _vote(b, packet(plan, b), reject=["action"], answer=disputed_answer))
    with pytest.raises(ValueError):
        blind.score(data, plan, changed, third)
