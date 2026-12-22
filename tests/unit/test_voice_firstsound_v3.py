"""Synthetic voice streams. Event order is the oracle, not a network latency estimate."""

import asyncio

import pytest

from packages.voice import practice, runtime
from packages.voice.contracts import VoiceError
from packages.voice.practice_turn import PracticeTurn
from tests.unit.test_voice_runtime import Stub


async def run(stub, exercise=None):
    async with asyncio.timeout(2):
        return await runtime.run_turn(
            provider=stub,
            frames=stub.frames(),
            emit=stub.emit,
            stats=stub.stats,
            lookup=lambda _: [],
            exercise=exercise,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("panel", [True, False])
@pytest.mark.parametrize("chunk", [1, 100])
@pytest.mark.parametrize(
    ("mode", "raw", "probe", "lookahead"),
    [
        ("project", "请深挖我的项目", "请先简述你在项目中的职责。", ""),
        ("interview", "考我网络基础", "请解释 TCP 为什么不保留消息边界。", ""),
        ("interview", "考我网络基础", "Please explain flow control.", " N"),
        ("project", "请深挖我的项目", "你如何处理（例如“能重试吗？”）这类问题？", ""),
        ("interview", "考我网络基础", "Why not retry (even after a timeout)?", ""),
    ],
)
async def test_warm_speaker_runs_before_buffered_model_tail(
    panel, chunk, mode, raw, probe, lookahead
):
    stub = Stub(raw)
    exercise = None
    if panel:
        exercise = PracticeTurn()
        style = "project" if mode == "project" else "fundamentals"
        exercise.consent(practice.Brief("工程师", "", style))
    drained = False

    async def generate(*args, purpose, **kwargs):
        nonlocal drained
        assert purpose == "expert"
        head = probe + lookahead
        for offset in range(0, len(head), chunk):
            assert not stub.spoken
            yield head[offset : offset + chunk]
        # No await here. A non-blocking queue.put alone lets the model keep
        # the loop until its next I/O, even when the speaker is already warm.
        assert stub.delivered.is_set() and stub.spoken == [probe]
        yield "第二个问题是什么？"
        drained = True

    stub.generate = generate
    assert await run(stub, exercise) == probe
    assert drained and stub.stats.script_matched and stub.stats.interview_mode == mode
    assert stub.spoken == [probe]
    assert stub.events[1] == {"type": "answer", "text": probe}
    if panel:
        assert exercise.result.history[-1].question == probe


@pytest.mark.parametrize(
    "probe",
    [
        "如果没有确认（包括“已提交？”以及“未提交？”），为什么不能直接重试？",
        "你如何判断是否可用，为什么不能只看返回码？",
        "请解释这个问题。你如何判断是否需要回滚？",
        "请说明（如果条件成立。否则呢？）你会怎么验证？",
        "Please explain why Dr. Wu uses v3.12.1 (not v3.12.0)?",
        "请介绍《故障复盘？》里的处理方法？",
    ],
)
def test_no_partial_probe_on_any_prefix(probe):
    for i in range(len(probe)):
        assert not runtime._first_question(probe[:i], imperative=True)
    assert runtime._first_question(probe + "不要读。", imperative=True) == probe


@pytest.mark.asyncio
@pytest.mark.parametrize("panel", [False, True])
@pytest.mark.parametrize("chunk", [1, 100])
async def test_example_request_cannot_extend_a_completed_probe(panel, chunk):
    stub = Stub("请深挖我的项目")
    exercise = PracticeTurn() if panel else None
    if panel:
        exercise.consent(practice.Brief("工程师", "", "project"))
    first = "在支付对账中，你采用什么方法核实重复扣款"
    compound = first + "，能否举一个真实案例说明？"

    async def generate(*args, **kwargs):
        for i in range(0, len(compound), chunk):
            yield compound[i : i + chunk]

    stub.generate = generate
    assert await run(stub, exercise) == first + "？"
    assert stub.spoken == [first + "？"]
    assert stub.events[1] == {"type": "answer", "text": first + "？"}
    if panel:
        assert exercise.result.history[-1].question == first + "？"


@pytest.mark.parametrize(
    "probe",
    [
        "如果不清楚该怎么处理，能否举个你遇到过的故障？",
        "你判断哪个节点异常时，能否举例说明所用证据？",
        "请结合“如何验收，能否举一个例子”说明你的验收标准？",
        "关于归档策略，能否举个例子？",
    ],
)
def test_preserve_dependent_examples(probe):
    assert runtime._first_question(probe) == probe


def test_trim_only_the_outer_second_request():
    probe = "你如何验证（包括“怎么查，另外怎么复核？”）原始数据"
    assert runtime._first_question(probe + "，另外如何补发？") == probe + "？"


@pytest.mark.asyncio
async def test_rejected_delivery_cannot_reach_speaker():
    stub = Stub("请深挖我的项目")

    async def generate(*args, **kwargs):
        yield "请简述你的职责。"

    async def reject(event):
        if event["type"] == "answer":
            raise VoiceError("revoked")

    stub.generate = generate
    stub.emit = reject
    with pytest.raises(VoiceError, match="revoked"):
        await run(stub)
    assert not stub.spoken and stub.closed


@pytest.mark.asyncio
async def test_brief_echo_blocked_before_first_commit():
    stub = Stub("开始项目面试")
    exercise = PracticeTurn()
    source = "我负责剧团巡演的服装和道具调度"
    exercise.consent(practice.Brief("调度员", source, "project"))

    async def generate(*args, **kwargs):
        for char in "请介绍“" + source + "”的具体细节。":
            yield char

    stub.generate = generate
    with pytest.raises(VoiceError, match="protocol"):
        await run(stub, exercise)
    assert not stub.spoken and len(stub.events) == 1 and exercise.result is None


@pytest.mark.asyncio
async def test_review_waits_for_full_grounding_even_with_early_request():
    stub = Stub("结束面试并复盘")
    exercise = PracticeTurn()
    exercise.consent(practice.Brief("工程师", "", "project"))

    async def generate(*args, **kwargs):
        yield "请描述你的职责。"
        yield "你漏答了哪些细节？"
        await asyncio.sleep(0)
        assert not stub.spoken and len(stub.events) == 1 and exercise.result is None

    stub.generate = generate
    answer = await run(stub, exercise)
    assert "还没有可复盘" in answer and stub.stats.fact_corrected
    assert stub.spoken == [answer] and stub.events[1]["text"] == answer
