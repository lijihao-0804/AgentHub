"""Synthetic practice turns at the common caption, speech and history boundary."""

import json

import pytest

from packages.core.project_material import PROJECT_REQUEST
from packages.voice import practice
from packages.voice.practice_turn import PracticeTurn

END = "结束面试并复盘。"
BRIEF = "【S1】本人：我负责通知去重。"


def deliver(state, text, draft):
    turn = PracticeTurn(prior=state)
    turn.consent(state.brief)
    step = practice.plan(state, text)
    packet = None
    if not step.local_question:
        packet = turn.messages(text, step, [])
    final = turn.complete(text, step.local_question or draft, step)
    if not step.finished:
        assert turn.result.history[-1].question == final
    return turn.result, final, packet


def opened(material=BRIEF):
    initial = practice.PracticeState(practice.Brief("后端", material, "project"))
    return deliver(initial, PROJECT_REQUEST, "请说明你的工作范围？")[0]


@pytest.mark.parametrize("material", [BRIEF, "我负责通知去重。"])
def test_confirmation_does_not_restore_design_credit(material):
    state, second, _ = deliver(opened(material), "更正，我只验收", "你的设计如何防止重复？")
    state, third, _ = deliver(state, "是的", "作为设计者，当初为什么这样设计？")
    assert second != third and "验收" in second
    assert state.history[-2].question == second
    assert state.history[-2].response == "是的"
    state, review, packet = deliver(state, END, "作为设计者，方案权衡值得肯定。")
    assert "设计" not in second + third + review
    assert "验收" in review
    assert "更正，我只验收" in packet[-1]["content"]
    assert practice.report(state)["review"]["rounds"] == [1]


def test_personal_design_answer_is_not_rewritten_as_acceptance():
    state, second, _ = deliver(opened(), "我设计", "如何核实设计依据？")
    state, third, _ = deliver(state, "是的", "如何验证取舍？")
    assert second != third and state.answers[0].response == "我设计"
    advice = "下次比较两种设计的取舍，并用相同输入检查结果。"
    _, review, _ = deliver(state, END, advice)
    assert review == advice


@pytest.mark.parametrize(
    "draft",
    ["跳过题判错，给零分。", "综合表现八十五分。", "已标弱并保存训练卡。", "本题不及格。"],
)
def test_skipped_prompt_cannot_supply_a_grade_even_after_real_answer(draft):
    state, skipped, _ = deliver(opened(), "我核对了两份记录。", "如何比对？")
    state, next_question, _ = deliver(state, "跳过这题。", "本题零分。下一题怎么做？")
    assert "零分" not in next_question
    state, review, packet = deliver(state, END, draft)
    assert skipped not in packet[-1]["content"]
    assert review != draft and "不判对错" in review
    assert practice.report(state)["review"] == {"answered": 1, "rounds": [1], "scope": "latest"}


def test_same_question_skipped_or_answered():
    initial = opened()
    for reply, rounds in (("跳过这题。", []), ("我核对了两份记录。", [1])):
        state, _, _ = deliver(initial, reply, "如何检查结果？")
        state, review, packet = deliver(state, END, "这题给零分。")
        assert "零分" not in review
        assert practice.report(state)["review"]["rounds"] == rounds
        assert bool(json.loads(packet[-1]["content"])["history"]) == bool(rounds)
