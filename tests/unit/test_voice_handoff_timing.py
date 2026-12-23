"""Event ordering at the foreground-to-expert transition, without wall-clock thresholds."""

import asyncio

import pytest

from packages.voice.contracts import VoiceError
from tests.unit.test_voice_runtime import Stub

QUESTION = "航班准点率和平均延误时间有什么关系？请举一个反例。"
INTRO = "先看准点率的统计口径。"
ANSWER = "仅凭准点率无法确定平均延误时间。"
FIRST = b"\x00\x01\x11\x00"


@pytest.mark.asyncio
async def test_idle_speaker_gets_first_expert_clause_before_buffered_tail():
    stream = Stub(QUESTION)
    stream.blocks = [bytes(6), bytes(2) + FIRST]
    at_tail = []

    async def generate(*args, purpose, **kwargs):
        stream.calls.append(purpose)
        if purpose == "foreground":
            yield INTRO
            return
        assert purpose == "reasoning"
        await stream.delivered.wait()
        yield INTRO[:3]
        yield INTRO[3:] + ANSWER
        at_tail.extend(stream.spoken)
        yield "还要看延误时长。"

    stream.generate = generate
    final = await stream.run()
    assert at_tail == [INTRO, ANSWER]
    assert final == INTRO + ANSWER + "还要看延误时长。" == "".join(stream.spoken)
    assert sorted(stream.calls) == ["foreground", "reasoning"]
    assert [e for e in stream.events if isinstance(e, bytes)] == [FIRST] * len(stream.spoken)
    assert stream.stats.script_matched


@pytest.mark.asyncio
async def test_revocation_and_first_audio_ready_together_drop_pending_pcm():
    stream = Stub("请解释如何防止重复提交")
    synthesizing = asyncio.Event()
    released = asyncio.Event()

    async def generate(*args, **kwargs):
        yield "先查询记录。"
        await synthesizing.wait()
        released.set()
        raise VoiceError("revoked")

    async def speak(text):
        synthesizing.set()
        await released.wait()
        yield FIRST

    stream.generate = generate
    stream.speak = speak
    with pytest.raises(VoiceError, match="revoked"):
        await stream.run()
    assert not stream.delivered.is_set()
    assert stream.closed and not stream.stats.script_matched


@pytest.mark.asyncio
async def test_cancel_drops_late_pcm_even_if_speaker_finishes_its_read():
    stream = Stub("请解释如何防止重复提交")
    waiting = asyncio.Event()

    async def generate(*args, **kwargs):
        yield "先查询记录。"
        await asyncio.Event().wait()

    async def speak(text):
        waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            yield FIRST

    stream.generate = generate
    stream.speak = speak
    task = asyncio.create_task(stream.run())
    await asyncio.wait_for(waiting.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed and not stream.delivered.is_set()
    assert not stream.stats.script_matched


@pytest.mark.asyncio
async def test_intro_and_duplicate_alone_cannot_complete_as_answer():
    stream = Stub(QUESTION)

    async def generate(*args, purpose, **kwargs):
        if purpose == "reasoning":
            await stream.delivered.wait()
        yield INTRO

    stream.generate = generate
    with pytest.raises(VoiceError, match="empty_answer"):
        await stream.run()
    assert stream.spoken == [INTRO]
    assert not stream.stats.script_matched


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["foreground", "reasoning"])
async def test_revoked_generation_fences_intro_audio_before_relay_cleanup(source):
    stream = Stub(QUESTION)
    synthesizing = asyncio.Event()
    denied = asyncio.Event()

    async def generate(*args, purpose, **kwargs):
        if purpose == "foreground":
            yield INTRO
        if purpose == source:
            await synthesizing.wait()
            denied.set()
            raise VoiceError("revoked")
        await asyncio.Event().wait()

    async def speak(text):
        assert text == INTRO
        synthesizing.set()
        await denied.wait()
        yield FIRST

    stream.generate = generate
    stream.speak = speak
    with pytest.raises(VoiceError, match="revoked"):
        await stream.run()
    assert stream.closed and not stream.delivered.is_set()
    assert "tts_first_audio_ms" not in stream.stats.timings


@pytest.mark.asyncio
async def test_revocation_after_foreground_closed_stops_expert_audio():
    stream = Stub(QUESTION)
    denied = asyncio.Event()
    reading_expert = asyncio.Event()

    async def generate(*args, purpose, **kwargs):
        if purpose == "foreground":
            yield INTRO
            return
        await stream.delivered.wait()
        yield ANSWER
        await reading_expert.wait()
        denied.set()
        raise VoiceError("revoked")

    async def speak(text):
        if text == INTRO:
            yield FIRST
            return
        reading_expert.set()
        await denied.wait()
        yield b"\x02\x00"

    stream.generate = generate
    stream.speak = speak
    with pytest.raises(VoiceError, match="revoked"):
        await stream.run()
    assert [e for e in stream.events if isinstance(e, bytes)] == [FIRST]
