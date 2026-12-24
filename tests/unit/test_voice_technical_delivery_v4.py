"""Offline speech delivery checks. Events impose ordering without network timing."""

import asyncio

import pytest

from packages.voice.contracts import VoiceError
from tests.unit.test_voice_handoff_timing import INTRO, QUESTION
from tests.unit.test_voice_runtime import PCM, Stub

pytestmark = pytest.mark.asyncio


def _answers(stream):
    return [e["text"] for e in stream.events if isinstance(e, dict) and e["type"] == "answer"]


@pytest.mark.parametrize("size", [1, 100])
@pytest.mark.parametrize(
    "question,claim,fix",
    [
        ("TCP 如何处理消息边界？", "TCP 保留消息边界。", "不保留消息边界"),
        ("读已提交会脏读吗？", "读已提交允许脏读。", "禁止脏读"),
    ],
)
async def test_short_batched_assertion_is_checked_before_text_and_tts(size, question, claim, fix):
    stream = Stub(question)
    prefix = "先看定义。再看约束。"
    drained = []

    async def generate(*args, **kwargs):
        yield "先看定义。"
        await stream.delivered.wait()
        rest = "再看约束。" + claim + "后续推论。"
        for i in range(0, len(rest), size):
            yield rest[i : i + size]
        drained.append(True)

    stream.generate = generate
    answer = await stream.run()
    assert drained and stream.stats.fact_corrected
    assert answer.startswith(prefix) and fix in answer and "后续推论" not in answer
    assert all(claim not in text for text in _answers(stream) + stream.spoken)
    assert answer == _answers(stream)[-1] == "".join(stream.spoken)


@pytest.mark.parametrize("size", [1, 100])
async def test_technical_operators_are_not_speech_stops(size):
    stream = Stub("请解释如何比较两个值")
    line = "当 left != right 时，返回 List<?> 中的元素。"

    async def generate(*args, **kwargs):
        for i in range(0, len(line), size):
            yield line[i : i + size]
        await stream.delivered.wait()

    stream.generate = generate
    assert await stream.run() == line
    assert stream.spoken == _answers(stream) == [line]


async def test_probe_generic_wildcard_is_not_the_end_of_the_question():
    stream = Stub("你来当面试官，考我一道 Java 题")
    question = "请解释 List<?> 和 List<Object> 有何区别？"

    async def generate(*args, **kwargs):
        for char in question:
            yield char
        await stream.delivered.wait()
        yield "再举个例子？"

    stream.generate = generate
    assert await stream.run() == question
    assert stream.spoken == [question]


async def test_truncated_operator_is_never_released():
    stream = Stub("请解释如何比较两个值")

    async def generate(*args, **kwargs):
        yield "判断条件是 a !"
        raise VoiceError("voice_incomplete")

    stream.generate = generate
    with pytest.raises(VoiceError, match="voice_incomplete"):
        await stream.run()
    assert not stream.spoken and not _answers(stream)
    assert not stream.stats.script_matched


async def test_turn_cancellation_survives_a_provider_clearing_its_own_cancel():
    stream = Stub("请解释如何处理消息")
    reading = asyncio.Event()

    async def generate(*args, **kwargs):
        yield "先读长度。"

    async def speak(text):
        reading.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            asyncio.current_task().uncancel()
            yield PCM

    stream.generate = generate
    stream.speak = speak
    task = asyncio.create_task(stream.run())
    await asyncio.wait_for(reading.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not stream.delivered.is_set() and stream.closed
    assert "tts_first_audio_ms" not in stream.stats.timings
    assert not stream.stats.usage.complete


async def test_cancel_stops_reading_before_a_late_fragment_can_form_a_clause():
    stream = Stub("请解释如何处理消息")
    advanced = []

    async def generate(*args, **kwargs):
        yield "先确认长度。"
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            asyncio.current_task().uncancel()
            yield "未完成"
            advanced.append(True)
            yield "的后续内容。"

    stream.generate = generate
    task = asyncio.create_task(stream.run())
    await asyncio.wait_for(stream.delivered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not advanced and stream.closed
    assert _answers(stream) == stream.spoken == ["先确认长度。"]


@pytest.mark.parametrize("refuted", [True, False])
async def test_batched_comma_claim_keeps_its_qualification(refuted):
    stream = Stub("TCP 如何处理消息边界？")
    head = "先看定义。"
    claim = "TCP 协议本身能保留消息边界，"
    tail = "这个说法不成立。" if refuted else "接收端无需拆包。"

    async def generate(*args, **kwargs):
        yield head
        await stream.delivered.wait()
        for char in claim + tail:
            yield char

    stream.generate = generate
    answer = await stream.run()
    if refuted:
        assert answer == head + claim + tail and not stream.stats.fact_corrected
    else:
        assert stream.stats.fact_corrected and "不保留消息边界" in answer
        assert all(claim not in text for text in _answers(stream))
    assert answer == "".join(stream.spoken)
    assert len(stream.spoken) == 2


async def test_warm_foreground_then_checked_expert_and_no_partial_tail():
    stream = Stub(QUESTION)
    head = "要比较相同口径。"
    expert_audio = asyncio.Event()
    emit = stream.emit

    async def observe(item):
        await emit(item)
        if item == PCM and len(stream.spoken) == 2:
            expert_audio.set()

    async def generate(*args, purpose, **kwargs):
        stream.calls.append(purpose)
        if purpose == "foreground":
            yield INTRO
            return
        await stream.delivered.wait()
        assert stream.spoken == [INTRO]
        for char in INTRO + head:
            yield char
        await expert_audio.wait()
        yield "未完成的比较条件 x !"
        raise VoiceError("voice_incomplete")

    stream.generate = generate
    stream.emit = observe
    with pytest.raises(VoiceError, match="voice_incomplete"):
        await stream.run()
    assert sorted(stream.calls) == ["foreground", "reasoning"]
    assert stream.spoken == [INTRO, head]
    assert _answers(stream) == [INTRO, INTRO + head]
    assert stream.stats.tts_started == stream.stats.tts_finished == 2
    assert not stream.stats.script_matched
