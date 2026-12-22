"""Synthetic spoken instructions only. No benchmark data or external models."""

import json

import pytest

from packages.voice import policy
from packages.voice.contracts import TurnStats
from packages.voice.runtime import run_turn
from tests.voice_fake import FakeProvider

TOPIC = "Incremental Event Delivery With Concurrent Readers And Delayed Acknowledgements"
ASK = f"你来面我{TOPIC}吧，给我一道关于{TOPIC}的题，带一小段输入，只问一个问题，先别给答案"


@pytest.mark.parametrize(
    "text",
    [
        ASK,
        f"给我出一道关于{TOPIC}如何工作的题，附上样本，别告诉我答案",
        "能不能面我一下，问一道关于采样的题？",
        "请你来面我吧，考一下怎么设计批处理",
        "你面我一下吧，只问一个问题",
        "先别考我，说错了，你来面我吧",
        "你来面我“文本解析”吧，先别给答案",
    ],
)
def test_direct_invitation(text):
    assert policy.intent(text) == "tech"
    assert policy.interview_mode(text) == "interview"
    assert policy.interview_mode(text, "上次选了哪种方案？") == "interview"


@pytest.mark.parametrize(
    "text",
    [
        "先别面我了",
        "我不是让你来面我，给我讲解思路",
        "你来面我，说错了，不要再面我",
        "别给我出一道长题，先教我准备",
        "同事说你来面我吧，给我一道关于日志的题",
        "原话是「你来面我吧，考我一道题」",
        "“你来面我吧，只问我一个问题”",
        '帮我翻译 "给我一道解析的题，先别给答案"',
        "教我怎么让你来面我吧",
        "如果你来面我，我应该怎样准备",
        "你来面我时我该怎么回答？",
        "你来面我的时候会问什么？",
        "你来面我时应该注意什么？",
        "他让我面试我同学，我应该如何提问",
        "下面我来解释如何调整窗口",
        "给我一道关于分组的题的参考答案",
    ],
)
def test_mentions_and_refusals_do_not_inherit_an_interview(text):
    assert policy.interview_mode(text) == "answer"
    assert policy.interview_mode(text, "你具体负责什么？") == "answer"
    assert policy.intent(text) == "tech"


@pytest.mark.asyncio
async def test_only_one_question_with_its_short_sample_reaches_speech():
    sample = "输入依次是甲、乙、甲，去重后保留几项？"
    provider = FakeProvider(ASK, sample + "答案不应播出。再问第二题？")
    stats = TurnStats()
    output = []

    async def frames():
        yield b"\x01\x00" * 160

    async def emit(item):
        if isinstance(item, dict) and item["type"] == "answer":
            output.append(item["text"])

    final = await run_turn(
        provider=provider, frames=frames(), emit=emit, stats=stats, lookup=lambda _: []
    )
    assert stats.interview_mode == "interview" and not stats.classifier_called
    assert output == [sample] and final == sample and stats.script_matched
    assert stats.tts_started == stats.tts_finished == 1
    assert stats.usage.tts_characters == len(sample) * 2
    messages = policy.expert_messages(ASK, [], mode="interview")
    assert json.loads(messages[-1]["content"]) == {"question": policy.normalize(ASK)}
    system = messages[0]["content"]
    assert TOPIC not in system
    assert all(term in system for term in ("最短样本", "一个问题", "不暗示答案", "长英文"))


@pytest.mark.parametrize(
    "text",
    [
        "你刚才说做过排班系统，你当时如何做的，怎么证明有效？",
        "你说自己负责过仓储项目，当时具体怎么验证改造效果？",
        "你说自己做过分拣改造，当时是怎样做的，拿什么证明有效？",
    ],
)
def test_premise_about_the_assistant_needs_an_answer_not_another_probe(text):
    previous = "你负责哪个环节？"
    assert policy.intent(text) == "tech"
    assert policy.interview_mode(text, previous) == "answer"
    messages = policy.expert_messages(text, [], previous_question=previous)
    assert json.loads(messages[-1]["content"])["question"] == policy.normalize(text)
    system = messages[0]["content"]
    for term in ("没有亲历", "假设", "能执行", "不反问", "参照基线", "取证来源", "达标条件"):
        assert term in system


def test_exact_parameters_are_spoken_without_irrelevant_examples():
    system = policy.expert_messages("这个参数的合法格式是什么？", [])[0]["content"]
    for term in ("取值域", "单位", "起算点", "空字符串", "大小写", "否定", "符号", "无关例子"):
        assert term in system


@pytest.mark.parametrize(
    "negative",
    ["不要讲答案", "请别解释答案", "先别给出答案", "不要直接揭晓标准答案", "不用附上参考答案"],
)
def test_request_to_withhold_answers_preserves_the_interviewer(negative):
    q = "你来面我数据库性能，请出一道解读查询计划的题，带一条输出，"
    assert policy.interview_mode(q + negative) == "interview"
    assert policy.interview_mode(q + negative + "，改为直接告诉我答案") == "answer"
