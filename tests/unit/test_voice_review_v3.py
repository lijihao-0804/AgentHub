"""Synthetic, authorized question/reply pairs. No provider or stored sessions."""

import json
from dataclasses import replace

import pytest

from packages.voice import practice, public_cards
from packages.voice.contracts import VoiceError
from packages.voice.practice_turn import PracticeTurn

END = "结束面试并复盘"


def deliver(state, text, answer):
    turn = PracticeTurn(prior=state)
    turn.consent(state.brief)
    spoken = turn.complete(text, answer, practice.plan(state, text))
    return turn.result, spoken


def start(question="你负责哪个环节？", style="project"):
    brief = practice.Brief("质检员", "任职材料不可代替真实作答", style)
    return deliver(practice.PracticeState(brief), "开始面试", question)[0]


def prompt(state, text=END, cards=()):
    return practice.messages(state, text, practice.plan(state, text), list(cards))


@pytest.mark.parametrize(
    "reply",
    [
        "我们核对了编号。",
        "我负责联络。团队核实了单据。",
        "我的部门复核了票据。",
        "如果有机会，我核对原始编号。",
        "我核对了编号，更正一下，是同事做的。",
        "我建议核对原件。",
    ],
)
def test_no_individual_credit(reply):
    assert not practice.plan(start(), reply).concrete


@pytest.mark.parametrize(
    "bad",
    [
        "你亲自核对了全部编号。",
        "准确率达９９％。",
        "你认为无需再核验。",
        "上轮没有提到复测。",
        "「核对编号」和「检查库存」都很关键。",
        "你漏答了验收条件。",
        "回答很好，继续加油！",
    ],
)
def test_team_claim_not_promoted_to_personal_result(bad):
    state, _ = deliver(start(), "我们核对了编号。", "验收条件是什么？")
    final, spoken = deliver(state, END, bad)
    assert final.finished and final.evidence == 0
    assert "交接" in spoken and "退回" in spoken and bad not in spoken


def test_correction_replaces_old_pair_and_drops_unanswered_prompt():
    original = start()
    state, _ = deliver(original, "我核对了全部底稿。", "核对方法是什么？")
    state, _ = deliver(state, "更正，是同事核对，我只做交接。", "你如何处理缺页？")
    messages = prompt(state)
    assert all(term not in str(messages) for term in ("全部底稿", "缺页", "核对方法"))
    assert json.loads(messages[-1]["content"])["history"] == [
        {"asked": original.history[-1].question, "reply": "更正，是同事核对，我只做交接。"}
    ]
    assert state.round == 2 and state.answers[0].number == 1 and state.evidence == 0
    _, spoken = deliver(state, END, "“我核对了全部底稿”说明经验丰富。")
    assert "全部底稿" not in spoken and "交接" in spoken


@pytest.mark.parametrize("text", [END, "我没听懂，请再解释一下。", "换个问题。", "不知道"])
def test_limit_control_is_not_an_answer(text):
    state = replace(start("未答的条件是什么？"), round=12)
    assert "未答的条件" not in str(prompt(state, text))
    final, spoken = deliver(state, text, "你已经说明了条件。")
    assert "还没有可复盘的作答" in spoken and not final.history


def test_last_answer_can_still_support_a_concrete_public_counterexample():
    state = replace(start("TCP 保留消息边界吗？", "fundamentals"), round=12)
    final, spoken = deliver(state, "TCP 保留消息边界。", "你说过每次都能读完。")
    assert "半条消息" in spoken and "TCP" in spoken and final.finished


def test_question_can_veto_a_platform_specific_fallback():
    state = start("Python线程池如何扩容？", "fundamentals")
    state, _ = deliver(state, "核心线程都忙时，无界队列先入队。", "如何验证？")
    _, spoken = deliver(state, END, "你说过一定扩容。")
    assert "对照实验" in spoken and "Java" not in spoken


def test_same_turn_correction_removes_stale_fact_and_metric():
    state = start("你如何理解消息边界？", "fundamentals")
    reply = "TCP 保留消息边界。实测99%，更正，刚才把协议说错了，需要重测。"
    state, _ = deliver(state, reply, "还有哪些前提？")
    card = public_cards.lookup("TCP 保留消息边界。")[0]
    assert card["fact"] not in str(prompt(state, cards=[card]))
    _, spoken = deliver(state, END, "准确率达99%。")
    assert "对照实验" in spoken and "99%" not in spoken and "TCP" not in spoken


def test_old_question_cannot_supply_reference_for_new_answer():
    state = start("TCP 保留消息边界吗？", "fundamentals")
    state, _ = deliver(state, "TCP 保留消息边界。", "声音强弱与什么有关？")
    state, _ = deliver(state, "与振幅有关。", "如何改变音调？")
    card = public_cards.lookup("TCP 保留消息边界。")[0]
    assert card["fact"] not in str(prompt(state, cards=[card]))
    _, spoken = deliver(state, END, "你认为音调等于振幅。")
    assert "TCP" not in spoken and "对照实验" in spoken


@pytest.mark.parametrize(
    ("reply", "probe", "check"),
    [
        ("我抽检了三批陶坯。", "换一批样本", "复测"),
        ("我核对了装订前的页码。", "记录对不上", "原件"),
    ],
)
def test_project_repeat_and_review_are_specific_without_quoting(reply, probe, check):
    question = "你的具体职责是什么？"
    state = start(question)
    assert "验收标准" in prompt(state, reply)[0]["content"]
    state, asked = deliver(state, reply, question)
    assert probe in asked and state.evidence == 1
    final, spoken = deliver(state, END, "你独立完成了整个项目。")
    assert check in spoken and reply not in spoken
    assert reply not in str(practice.report(final)) + repr(final)


def test_good_review_kept_and_disclosure_still_fails_before_rewrite():
    state, _ = deliver(start(), "我访谈了两组顾客。", "怎样核验反馈？")
    good = "访谈能解释购买动机。下次把反馈与实际复购记录比对，检查意愿是否转为行动。"
    assert deliver(state, END, good)[1] == good
    with pytest.raises(VoiceError):
        deliver(state, END, "你说“任职材料不可代替真实作答”。")
