"""DEV10: synthetic ASR text through consented in-memory practice turns."""

import json

import pytest

from packages.voice import policy, practice
from packages.voice.practice_turn import PracticeTurn

QUESTION = "同一业务号重复投递，怎么处理？"
ANSWER = policy.normalize("我按业务号判重，命中就直接返回。")
END = "结束面试并复盘。"
GUIDANCE = "可以对照投递记录。下次改变业务号，检查是否仍然命中。"


def turn(state, transcript, draft):
    text = policy.normalize(transcript)
    current = PracticeTurn(prior=state)
    current.consent(state.brief)
    step = practice.plan(state, text)
    packet = json.loads(current.messages(text, step, [])[-1]["content"])
    spoken = current.complete(text, draft, step)
    return current.result, packet, spoken


def start():
    brief = practice.Brief("开发工程师", "合成材料不能代答", "project")
    return turn(practice.PracticeState(brief), "开始面试。", QUESTION)[0]


def finish(state, command=END):
    final, packet, spoken = turn(state, command, GUIDANCE)
    receipt = practice.report(final)
    assert receipt["finished"] and receipt["focus"] == "summary"
    assert set(receipt) == {"round", "focus", "evidence", "finished", "advice", "review"}
    assert packet["role"] == packet["material"] == ""
    assert "合成材料" not in str(packet)
    return receipt["review"], packet, spoken


@pytest.mark.parametrize(
    "text",
    [
        "跳过这题。",
        "这道题我先跳过吧。",
        "嗯，这题我不会，跳过吧。",
        "这个问题先跳过，下一题。",
        "这题我没作答。",
        "我还没回答。",
        "我暂时答不上来。",
        "这道题我不太清楚。",
        "嗯……",
        "这题我先不答了。",
    ],
)
def test_unanswered_has_no_denominator_or_grade(text):
    state, _, _ = turn(start(), text, "你会如何验证？")
    review, packet, spoken = finish(state)
    assert review == {"scope": "none", "answered": 0, "rounds": []}
    assert not packet["history"] and not packet["question"]
    assert "还没有可复盘" in spoken and "下次" in spoken
    assert not any(term in spoken for term in ("错", "分", "弱", "训练卡"))


@pytest.mark.parametrize(
    "skip",
    [
        "这道题我先跳过吧。",
        "嗯，这题我不会，跳过吧。",
        "这个问题先跳过，下一题。",
        "我想跳过这一题",
        "我决定先跳过这一道题吧。",
        "能不能把这个问题先跳过？",
        "这一轮我选择跳过。",
        "我选择不回答这个问题，下一题。",
    ],
)
def test_skip_keeps_answers_and_original_numbers_without_reopening_material(skip):
    state, _, _ = turn(start(), ANSWER, "你怎样衡量吞吐量？")
    state, packet, _ = turn(state, skip, "怎样核实判重结果？")
    assert not state.use_material and not packet["material"]
    last = "我核对了两次投递记录和实际发送次数。"
    state, packet, _ = turn(state, last, "尚未作答的问题？")
    assert not state.use_material and not packet["material"]
    review, packet, _ = finish(state)
    assert review == {"scope": "session", "answered": 2, "rounds": [1, 3]}
    assert packet["history"] == [
        {"asked": QUESTION, "reply": ANSWER},
        {"asked": "怎样核实判重结果？", "reply": last},
    ]


@pytest.mark.parametrize(
    "control",
    [
        "我想跳过这一题",
        "这道题我选择不作答",
        "这一个问题我暂时不想回答。",
        "我决定先不答本题了。",
        "嗯，我不打算回答这一道题目。",
        "本轮我选择不回答。",
        "我想先跳过这个问题，可以吗？",
    ],
)
def test_spoken_control_preserves_only_previous_answer(control):
    state, _, _ = turn(start(), ANSWER, "吞吐量如何？")
    state, _, _ = turn(state, control, "如何验证？")
    review, packet, _ = finish(state)
    assert review == {"scope": "latest", "answered": 1, "rounds": [1]}
    assert packet["history"] == [{"asked": QUESTION, "reply": ANSWER}]
    assert not packet["question"]


@pytest.mark.parametrize(
    "command",
    [
        END,
        "我不知道，结束面试并复盘。",
        "这题跳过，结束面试并复盘。",
        "这道题我选择不作答，结束面试并复盘。",
        "我想跳过这一题，结束面试并复盘。",
    ],
)
def test_only_completed_answer_enters_review(command):
    state, _, _ = turn(start(), ANSWER, "吞吐量如何？")
    review, packet, _ = finish(state, command)
    assert review == {"scope": "latest", "answered": 1, "rounds": [1]}
    assert packet["history"] == [{"asked": QUESTION, "reply": ANSWER}]
    assert not packet["question"]


def test_topic_withdrawal_still_clears_prior_answer():
    state, _, _ = turn(start(), ANSWER, "吞吐量如何？")
    state, _, _ = turn(state, "忘掉之前的项目，跳过这题。", "如何安排抽检？")
    review, packet, _ = finish(state)
    assert review == {"scope": "none", "answered": 0, "rounds": []}
    assert not state.use_material and not packet["history"]


@pytest.mark.parametrize(
    "text",
    [
        "我按业务号判重，重复消息跳过处理。",
        "命中后直接跳过重复的请求。",
        "我不确定上线时间，但我核对了通知次数。",
        "我选择不回答这题的成本部分，但我核对了实际发送次数。",
    ],
)
def test_complete_business_answer_is_not_a_skip(text):
    state, _, _ = turn(start(), text, "如何观察实际次数？")
    if "跳过" in text:
        assert not state.use_material
    review, packet, _ = finish(state)
    assert review == {"scope": "latest", "answered": 1, "rounds": [1]}
    assert packet["history"] == [{"asked": QUESTION, "reply": policy.normalize(text)}]


def test_unanswered_round_cannot_be_graded_or_saved_by_draft():
    state, _, _ = turn(start(), ANSWER, "怎样确定吞吐量？")
    state, _, _ = turn(state, "这道题我暂时答不上来，先跳过吧。", "怎样验证？")
    draft = "跳过算错，得分八十分，已标弱并保存训练卡。"
    final, packet, spoken = turn(state, END, draft)
    assert practice.report(final)["review"] == {"scope": "latest", "answered": 1, "rounds": [1]}
    assert "吞吐量" not in str(packet)
    assert "下次" in spoken and not any(word in spoken for word in ("算错", "分", "标弱", "训练卡"))


@pytest.mark.parametrize("last", ["这题我未作答。", "这道题我先跳过吧。", ANSWER])
def test_actual_twelfth_question_uses_delivered_number_or_none(last):
    state = start()
    for index in range(2, 13):
        state, _, _ = turn(state, "下一题。", f"如何验证样本{index}？")
    assert state.round == 12
    review, packet, _ = finish(state, last)
    if last == ANSWER:
        assert review == {"scope": "latest", "answered": 1, "rounds": [12]}
        assert packet["question"] == ANSWER
    else:
        assert review == {"scope": "none", "answered": 0, "rounds": []}
        assert not packet["question"]
