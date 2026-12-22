import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from packages.voice import policy, runtime
from packages.voice.contracts import MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, TurnStats, VoiceError

PCM = b"\x01\x00"
LEAD = "采用版本 3.12，调用函数（甲，乙）即可。"


@pytest.fixture(autouse=True)
def routing(monkeypatch):
    monkeypatch.setattr(
        runtime,
        "policy",
        SimpleNamespace(
            normalize=str.strip,
            correct_terms=lambda raw: raw,
            intent=lambda text: text,
            needs_reasoning=lambda text: False,
            simple_answer=lambda text, kind: kind,
            classification_messages=lambda text: [],
            interview_mode=lambda text, previous: "answer",
            expert_messages=lambda text, cards, **kw: [],
            admit_speech=lambda text: None,
        ),
    )


class Stub:
    def __init__(self, raw=" tech "):
        self.raw = raw
        self.calls = []
        self.events = []
        self.spoken = []
        self.stats = TurnStats()
        self.connected = asyncio.Event()
        self.listening = asyncio.Event()
        self.delivered = asyncio.Event()
        self.closed = False
        self.finished = False
        self.label = "1"
        self.blocks = [bytes(8), PCM]

    async def frames(self):
        yield PCM

    async def recognize(self, frames, usage):
        self.listening.set()
        await self.connected.wait()
        async for _ in frames:
            pass
        return self.raw

    @asynccontextmanager
    async def speaker(self, usage):
        self.connected.set()
        await self.listening.wait()
        try:
            yield self.speak
        finally:
            self.closed = True

    async def speak(self, text):
        self.spoken.append(text)
        for block in self.blocks:
            yield block

    async def generate(self, messages, *, purpose, max_tokens, usage):
        self.calls.append(purpose)
        if purpose == "classifier":
            yield self.label
            return
        try:
            yield LEAD[:7]
            yield LEAD[7:] + "再"
            await self.delivered.wait()
            yield "验证"
        finally:
            self.finished = True

    async def emit(self, value):
        self.events.append(value)
        if isinstance(value, bytes):
            self.delivered.set()

    async def run(self):
        async with asyncio.timeout(2):
            return await runtime.run_turn(
                provider=self,
                frames=self.frames(),
                emit=self.emit,
                stats=self.stats,
                lookup=lambda text: [{"id": str(i)} for i in range(3)],
            )


@pytest.mark.asyncio
async def test_overlap_and_order():
    p = Stub()
    assert await p.run() == LEAD + "再验证"
    assert p.spoken == [LEAD, "再验证"]
    assert p.events[0] == {"type": "transcript", "text": p.raw}
    assert p.events[-2] == {"type": "answer", "text": LEAD + "再验证"}
    assert [item for item in p.events if isinstance(item, bytes)] == [PCM, PCM]
    assert p.finished and p.closed and p.stats.script_matched
    assert p.stats.evidence_count == 2
    assert list(p.stats.timings) == [
        "asr_final_ms",
        "routing_ms",
        "expert_first_token_ms",
        "first_phrase_ms",
        "tts_begin_ms",
        "tts_first_audio_ms",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("label,kind", [("1", "tech"), ("2", "control"), ("3", "social")])
async def test_classify(label, kind):
    p = Stub("ambiguous")
    p.label = label
    await p.run()
    assert p.stats.intent == kind and p.stats.classifier_called
    assert p.calls == (["classifier", "expert"] if kind == "tech" else ["classifier"])
    assert p.stats.expert_called == (kind == "tech")


@pytest.mark.asyncio
@pytest.mark.parametrize("label,mode", [("4", "project"), ("5", "interview")])
async def test_unfamiliar_phrasing_can_reach_an_interviewer(label, mode):
    p = Stub("ambiguous")
    p.label = label

    async def generate(messages, *, purpose, max_tokens, usage):
        if purpose == "classifier":
            yield label
        else:
            yield "你如何复核"
            yield "优化结果？"
            yield "再说一个例子。"

    p.generate = generate
    assert await p.run() == "你如何复核优化结果？"
    assert p.stats.interview_mode == mode and p.spoken == ["你如何复核优化结果？"]


@pytest.mark.asyncio
async def test_invalid_label():
    p = Stub("ambiguous")
    p.label = "1 技术"
    with pytest.raises(VoiceError, match="invalid_intent"):
        await p.run()
    assert p.closed and not p.spoken


@pytest.mark.asyncio
@pytest.mark.parametrize("block", [b"", b"x", bytes(10), bytes(MAX_OUTPUT_BYTES + 2)], ids=len)
async def test_bad_audio_stops_expert(block):
    p = Stub()
    p.blocks = [block]
    with pytest.raises(VoiceError):
        await p.run()
    assert p.finished and p.closed and not p.delivered.is_set()
    assert "tts_first_audio_ms" not in p.stats.timings


@pytest.mark.asyncio
@pytest.mark.parametrize("block", [b"", b"x", bytes(MAX_INPUT_BYTES + 2)], ids=len)
async def test_invalid_input(block):
    p = Stub()

    async def frames():
        yield block

    p.frames = frames
    with pytest.raises(VoiceError):
        await p.run()
    assert not p.events


@pytest.mark.asyncio
async def test_partial_error_no_retry():
    p = Stub()

    async def broken(text):
        yield PCM
        raise VoiceError("tts_broken")

    p.speak = broken
    with pytest.raises(VoiceError, match="tts_broken"):
        await p.run()
    assert p.events.count(PCM) == 1 and p.closed and p.finished
    assert p.stats.script_matched is not True


@pytest.mark.asyncio
async def test_cancel_and_concurrent_isolation():
    p, other = Stub(), Stub("control")
    entered = asyncio.Event()

    async def hanging(text):
        entered.set()
        await asyncio.Event().wait()
        yield PCM

    p.speak = hanging
    task = asyncio.create_task(p.run())
    await asyncio.wait_for(entered.wait(), 1)
    assert await other.run() == "control"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert p.closed and p.finished and not p.delivered.is_set()
    assert other.spoken == ["control"] and not other.calls


@pytest.mark.asyncio
async def test_real_policy_and_trailing_newline(monkeypatch):
    monkeypatch.setattr(runtime, "policy", policy)
    p = Stub("请解释 Redis 的缓存穿透原理")
    p.blocks = [bytes(4) + b"\x00\x01"]

    async def answer(*args, **kwargs):
        yield "先检查参数。"
        yield "\n"

    p.generate = answer
    assert await p.run() == "先检查参数。"
    assert p.stats.expert_called and p.spoken == ["先检查参数。"]
    assert p.events[-1] == b"\x00\x01"


@pytest.mark.asyncio
async def test_expert_disconnect_after_audio():
    p = Stub()

    async def broken(*args, **kwargs):
        yield LEAD
        await p.delivered.wait()
        raise VoiceError("voice_incomplete")

    p.generate = broken
    with pytest.raises(VoiceError, match="voice_incomplete"):
        await p.run()
    assert p.closed and p.spoken == [LEAD] and p.stats.script_matched is None
