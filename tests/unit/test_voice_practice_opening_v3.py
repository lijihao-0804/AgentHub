"""Exercise the real request builders with synthetic, non-assessment examples."""

import json

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import concise_reply
from packages.voice import policy, practice


@pytest.mark.parametrize("style", ["project", "mixed"])
def test_opening_uses_consented_operation_without_repeating_the_ownership_question(style):
    material = "我们将盘点从月末统一清点改成每天交班抽查。"
    state = practice.PracticeState(practice.Brief("库管员", material, style))
    start = "请开始面试。"
    step = practice.plan(state, start)
    reply = practice.messages(state, start, step, [])
    assert "怎样验证" in reply[0]["content"]
    assert "问其工作边界" not in reply[0]["content"]
    assert material not in reply[0]["content"]
    assert json.loads(reply[1]["content"])["material"] == material
    next_state = practice.advance(state, start, "每天你会怎么选取抽查对象？", step)
    switch = "换个话题。"
    other = practice.plan(next_state, switch)
    assert not other.use_material
    assert material not in str(practice.messages(next_state, switch, other, []))


def test_opening_without_material_preserves_scope_and_does_not_presuppose_a_decision():
    state = practice.PracticeState(practice.Brief("实习生", "", "project"))
    text = "请开始面试。"
    system = practice.messages(state, text, practice.plan(state, text), [])[0]["content"]
    assert "从一个实际任务" in system and "三选一" not in system


def test_expert_must_distinguish_stage_local_guarantees():
    rules = policy.expert_messages("多个阶段的质量检查能否保证每个环节都正确？", [])[0]["content"]
    assert "不把后一步保证倒推给前一步" in rules


def test_diagnosis_checks_qualification_of_actual_evidence():
    turn = CoachTurn(
        input_text="知识库检索已经命中，回答还是有错。怎么排查是哪里出了问题？",
        client_token="d" * 32,
        presentation="interactive-v1",
    )
    assert "适用条件是否仍对应" in concise_reply(turn)
