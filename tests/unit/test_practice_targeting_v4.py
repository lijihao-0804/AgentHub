"""Check targeting and data boundaries in the actual voice prompt builder."""

import json

import pytest

from packages.voice import practice


def prompt(state, text):
    step = practice.plan(state, text)
    messages = practice.messages(state, text, step, [])
    return messages[0]["content"], [json.loads(m["content"]) for m in messages[1:]]


@pytest.mark.parametrize(
    ("role", "material", "reply"),
    [
        ("展陈设计师", "我交付了展厅导视图。", "我对照动线检查了标识位置。"),
        ("采购助理", "我协助收货，主管决定是否退货。", "我只核对了送货单。"),
        ("制版员", "我决定调整套印顺序。", "我比对了两版样张。"),
        ("调度员", "团队准备试行分段派车。", "如果试行，我会观察等候时间。"),
    ],
)
@pytest.mark.parametrize("style", ["project", "mixed"])
def test_open_and_followup_preserve_attribution_and_data_boundary(role, material, reply, style):
    state = practice.PracticeState(practice.Brief(role, material, style))
    start = "开始面试。"
    opening, first = prompt(state, start)
    assert first[-1]["material"] == material
    question = "怎样检查这个环节？"
    state = practice.advance(state, start, question, practice.plan(state, start))
    followup, data = prompt(state, reply)
    assert data[0]["previous_question"] == question
    assert data[-1]["material"] == material and data[-1]["question"] == reply
    for system in (opening, followup):
        assert material not in system and role not in system and reply not in system
        assert "一个可核查点" in system and "岗位对象和动作" in system
        assert "不重问分工" in system and "先问本人环节" not in system
        assert "本人已交付" in system and "个人决策" in system
        assert "经手环节" in system and "不推定有决策权" in system
        assert "设想" in system and "证据不足不预设成效" in system


def test_correction_overrides_brief_and_switch_removes_both():
    material = "我决定了展品的包装方案。"
    state = practice.PracticeState(practice.Brief("布展员", material, "mixed"))
    start = "开始面试。"
    state = practice.advance(state, start, "选材有什么约束？", practice.plan(state, start))
    reply = "更正，是主管选材，我只协助封箱。"
    system, data = prompt(state, reply)
    assert "更正覆盖材料和历史" in system
    assert data[-1]["question"] == reply
    state = practice.advance(state, reply, "怎样核对封箱记录？", practice.plan(state, reply))
    system, data = prompt(state, "换个问题，考我基础原理。")
    assert "一个可核查点" in system and "不要求有实做经历" in system
    assert "本人已交付" not in system
    assert len(data) == 1 and not data[0]["history"] and not data[0]["material"]
    assert reply not in str(data)


@pytest.mark.parametrize("text", ["请解释这个概念。", "结束面试并复盘。"])
def test_non_question_turn_does_not_receive_interviewer_targeting(text):
    state = practice.PracticeState(practice.Brief("录音师", "协助录音。", "project"))
    system, _ = prompt(state, text)
    assert "一个可核查点" not in system and "本人已交付" not in system
