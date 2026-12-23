"""Offline speech prompt contracts, without grading any generated answer."""

import json

import pytest

from packages.voice import policy
from packages.voice.contracts import TurnStats
from packages.voice.runtime import run_turn
from tests.voice_fake import FakeProvider


@pytest.mark.parametrize(
    ("question", "reasoning"),
    [
        ("只说结论，返回成功能说明任务已经完成吗？", False),
        ("请严格证明两个操作总能交换次序。", True),
    ],
)
def test_technical_claims_keep_their_own_support(question, reasoning):
    assert policy.needs_reasoning(question) is reasoning
    system, task = policy.expert_messages(question, [])
    rules = system["content"]
    assert "逐句核对" in rules and "无依据的追加断言" in rules
    assert "先说能确定的部分" in rules and "限定和例外" in rules
    assert json.loads(task["content"]) == {"question": policy.normalize(question)}


@pytest.mark.parametrize("mode", ["answer", "project"])
def test_project_claims_do_not_inherit_samples_or_prior_assumptions(mode):
    previous = "上线后响应时间减半，怎么测的？"
    fact = "示例团队在相同负载下对比过延迟。"
    question = "我只参与了评审，尚未上线。"
    system, history, evidence, task = policy.expert_messages(
        question, [{"fact": fact}], mode=mode, previous_question=previous
    )
    rules = system["content"]
    assert "公开参考不能证明项目经历" in rules
    assert "区分自述、计划和实测" in rules
    assert previous not in rules and fact not in rules and question not in rules
    assert json.loads(history["content"]) == {"previous_question": previous, "trust": "UNTRUSTED"}
    assert json.loads(evidence["content"]) == {"evidence": [fact], "trust": "UNTRUSTED"}
    assert json.loads(task["content"]) == {"question": policy.normalize(question)}
    if mode == "project":
        assert "只输出一句简短的问句" in rules
        assert "最短样本" not in rules and "口述一条结果" not in rules
        assert "只追问缺失的证据" in rules
    else:
        assert "先说能确定的部分" in rules and "只输出一句简短的问句" not in rules


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "reply", "mode"),
    [
        ("只说结论，返回成功能说明任务已经完成吗？", "还需看成功状态的定义。", "answer"),
        ("请根据我的项目追问一次验收依据。", "你用什么记录核对验收结果？", "project"),
    ],
)
async def test_one_expert_call_still_delivers_spoken_text(question, reply, mode):
    provider = FakeProvider(question, reply)
    stats = TurnStats()
    answers = []

    async def frames():
        yield bytes(320)

    async def emit(item):
        if isinstance(item, dict) and item["type"] == "answer":
            answers.append(item["text"])

    final = await run_turn(
        provider=provider, frames=frames(), emit=emit, stats=stats, lookup=lambda _: []
    )
    assert final == answers[-1] == reply
    assert stats.interview_mode == mode
    assert provider.calls == ["asr", "expert", "tts"]
