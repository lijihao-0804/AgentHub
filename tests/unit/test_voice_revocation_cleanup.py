"""Synthetic turn boundaries, synchronized by events rather than latency thresholds."""

import asyncio

import pytest

from packages.voice.contracts import VoiceError
from tests.unit.test_voice_runtime import Stub

QUESTION = "航班准点率和平均延误时间有什么关系？请举一个反例。"
ANSWER = "仅凭准点率无法确定平均延误时间。"
FIRST = b"\x00\x01\x11\x00"


@pytest.mark.asyncio
async def test_expert_denial_precedes_suspended_close():
    stream = Stub("请解释如何防止重复提交")
    reading = asyncio.Event()
    closing = asyncio.Event()
    released = asyncio.Event()

    class Expert:
        first = True

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.first:
                self.first = False
                return "先查询记录。"
            await reading.wait()
            raise VoiceError("revoked")

        async def aclose(self):
            closing.set()
            await released.wait()

    async def speak(text):
        reading.set()
        await closing.wait()
        try:
            yield FIRST
        finally:
            released.set()

    stream.generate = lambda *args, **kwargs: Expert()
    stream.speak = speak
    with pytest.raises(VoiceError, match="revoked"):
        await stream.run()
    assert released.is_set() and stream.closed
    assert not stream.delivered.is_set()
    assert not stream.stats.usage.complete


@pytest.mark.asyncio
async def test_foreground_denial_during_expert_eof_cleanup_cannot_succeed():
    stream = Stub(QUESTION)
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def generate(*args, purpose, usage, **kwargs):
        if purpose == "foreground":
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise VoiceError("revoked") from None
        await started.wait()
        yield ANSWER
        await stream.delivered.wait()
        usage.expert_in = 12

    stream.generate = generate
    with pytest.raises(VoiceError, match="revoked"):
        await stream.run()
    assert stopped.is_set() and stream.closed
    assert not stream.stats.script_matched
    assert stream.stats.usage.expert_in == 12 and not stream.stats.usage.complete


@pytest.mark.asyncio
@pytest.mark.parametrize("first_pcm", [False, True])
async def test_cancel_during_first_segment_retains_only_partial_usage(first_pcm):
    stream = Stub("请解释如何防止重复提交")
    waiting = asyncio.Event()

    async def generate(*args, usage, **kwargs):
        usage.expert_in = 7
        yield "先查询记录。"
        await asyncio.Event().wait()

    async def speak(text):
        if first_pcm:
            yield FIRST
        waiting.set()
        await asyncio.Event().wait()

    stream.generate = generate
    stream.speak = speak
    task = asyncio.create_task(stream.run())
    await asyncio.wait_for(waiting.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed and stream.delivered.is_set() == first_pcm
    assert (stream.stats.tts_started, stream.stats.tts_finished) == (1, 0)
    assert stream.stats.usage.expert_in == 7 and not stream.stats.usage.complete


@pytest.mark.asyncio
async def test_cancel_during_expert_receipt_drain_after_complete_audio():
    stream = Stub("请解释如何防止重复提交")
    drained = asyncio.Event()

    async def generate(*args, **kwargs):
        yield "先查询记录。"
        await stream.delivered.wait()
        drained.set()
        await asyncio.Event().wait()

    stream.generate = generate
    task = asyncio.create_task(stream.run())
    await asyncio.wait_for(drained.wait(), 1)
    assert stream.stats.tts_started == stream.stats.tts_finished == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed and not stream.stats.usage.complete
