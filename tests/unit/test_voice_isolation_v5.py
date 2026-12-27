"""Offline ASGI isolation checks with synthetic ASR, generation, PCM and receipts."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import uuid4

import pytest

from apps.api.routes.voice import Media
from packages.core.errors.exceptions import AgentHubError
from packages.voice.contracts import TurnStats, VoiceError
from packages.voice.profile import estimate
from packages.voice.runtime import run_turn
from tests.unit import test_voice_transport as route

lab = route.lab
PCM = b"\x01\x00"


def _turn(lab):
    events = []
    with lab.open() as ws:
        route.start(ws)
        for _ in range(128):
            packet = ws.receive()
            if "bytes" in packet:
                events.append({"type": "pcm"})
                continue
            event = json.loads(packet["text"])
            events.append(event)
            if event["type"] in {"done", "cancelled", "error"}:
                return events
    pytest.fail("no terminal event")


@pytest.mark.parametrize(
    "field",
    [
        "我的验证码是六二八四五九",
        "我的邮箱是demo@example.invalid",
        "我的密码是蓝色小松鼠",
        "我的密码为Test00004",
        pytest.param("我的验证码是，六二八四五九", id="otp-pause"),
        pytest.param("我的密码就是蓝色小松鼠", id="spoken-password"),
        pytest.param("手机号码一三八零零零零零零零零", id="spoken-mobile"),
    ],
)
def test_ordinary_asr_private_field_never_echoed_or_sent_to_expert(lab, field):
    lab.provider.text = field + "，解释一下死锁。"
    prompts = _capture_prompts(lab)
    events = _turn(lab)
    # Normalization can change an ASR pause from a full-width comma to ASCII.
    marker = field.rsplit("，", 1)[-1]
    assert (marker in str(events), marker in str(prompts)) == (False, False)
    assert lab.provider.calls == ["asr"]
    assert events == [{"type": "error", "code": "VOICE_UNAVAILABLE"}]
    assert marker not in str(route.result(lab, "FAILED"))


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [PCM * 1600, None], ids=["pcm", "commit"])
async def test_denied_asr_cannot_drain_buffered_pcm_or_commit(queued):
    media = Media(None, None, asyncio.Event())
    frames = media.frames()
    media.queue.put_nowait(PCM * 1600)
    assert await anext(frames) == PCM * 1600
    media.queue.put_nowait(queued)
    # A parallel speaker check failed while the ASR stream was already open.
    media.denied.set()
    try:
        with pytest.raises(VoiceError):
            await anext(frames)
    finally:
        await frames.aclose()


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        pytest.param("Cookie 是什么？", "浏览器可以用它保存会话标识。", id="cookie"),
        pytest.param("JWT token 是什么？", "它可以携带签名声明。", id="jwt"),
        pytest.param("验证码是如何防重放的？", "使用后立即失效。", id="otp-replay"),
        pytest.param("密码是怎么加盐存储的？", "为每条记录生成随机盐。", id="salt"),
        pytest.param(
            "什么是 Cookie？", "Cookie 是浏览器保存的一小段数据。", id="cookie-definition"
        ),
    ],
)
def test_technical_question_and_definition_are_not_credentials(lab, question, answer):
    lab.provider.text = question
    lab.provider.answer = answer
    events = _turn(lab)
    assert events[0]["type"] == "transcript"
    assert events[-1]["type"] == "done"
    assert events[-1]["text"] == answer
    assert any(event["type"] == "pcm" for event in events)
    assert lab.provider.calls.count("expert") == 1
    route.result(lab, "SUCCEEDED")


def _next_request(lab, *, switch=False):
    grant = lab.grant
    access = replace(grant.access, subject_id=uuid4()) if switch else grant.access
    lab.authorize.return_value = replace(grant, request_key=uuid4().hex, access=access)
    lab.ledger.reserve.return_value = uuid4()


def _capture_prompts(lab):
    original = lab.provider.generate
    prompts = []

    async def record(messages, **kwargs):
        prompts.append(str(messages))
        async for chunk in original(messages, **kwargs):
            yield chunk

    lab.provider.generate = record
    return prompts


def test_private_generated_probe_cannot_be_spoken_or_become_next_prompt(lab):
    marker = "demo@example.invalid"
    lab.provider.text = "请你作为面试官，问我一道项目题。"
    lab.provider.answer = f"你的邮箱是{marker}吗？"
    events = _turn(lab)
    first_calls = list(lab.provider.calls)
    _next_request(lab)
    prompts = _capture_prompts(lab)
    lab.provider.text = "我负责消息分发。"
    lab.provider.answer = "如何验证？"
    assert _turn(lab)[-1]["type"] == "done"
    assert prompts and marker not in str(prompts)
    assert marker not in str(events) and "tts" not in first_calls
    assert events[-1]["type"] == "error"
    assert marker not in str(lab.ledger.finish.await_args_list)


@pytest.mark.parametrize("switch", [False, True])
def test_same_thread_cue_requires_same_subject(lab, switch):
    lab.provider.text = "请你作为面试官，问我一道项目题。"
    lab.provider.answer = "如何核验紫杉批次？"
    assert _turn(lab)[-1]["type"] == "done"
    # Simulate thread reuse even though durable binding should also forbid this.
    _next_request(lab, switch=switch)
    prompts = _capture_prompts(lab)
    lab.provider.text = "我负责消息分发。"
    lab.provider.answer = "如何验证？"
    assert _turn(lab)[-1]["type"] == "done"
    assert prompts and ("紫杉批次" in str(prompts)) == (not switch)
    assert "紫杉批次" not in str(lab.ledger.finish.await_args_list)


def test_one_denied_delivery_stops_inflight_pcm_and_queued_synthesis(lab):
    started, denied = asyncio.Event(), asyncio.Event()
    calls = []

    async def generate(messages, **kwargs):
        yield "第一段公开信息。"
        async with asyncio.timeout(2):
            await started.wait()
        yield "第二段已经进入队列等待合成。"
        yield "第三段需要重新验证授权情况。"

    async def binding(*args):
        # Only the third answer fails. A later successful read must not reopen it.
        if lab.binding.await_count == 3:
            calls.append("denied")
            denied.set()
            raise AgentHubError("FORBIDDEN", "denied", 403)

    @asynccontextmanager
    async def speaker(usage):
        async def speak(text):
            calls.append("tts")
            started.set()
            async with asyncio.timeout(2):
                await denied.wait()
            yield PCM

        yield speak

    lab.provider.generate = generate
    lab.provider.speaker = speaker
    lab.binding.side_effect = binding
    events = _turn(lab)
    assert events[-1]["type"] == "error"
    lab.ledger.finish.assert_awaited_once()
    receipt = lab.ledger.finish.await_args.kwargs
    assert receipt["status"] != "SUCCEEDED" and receipt["estimated_cny"] is None
    assert (calls, sum(e["type"] == "pcm" for e in events)) == (["tts", "denied"], 0)


def test_first_dispatch_denial_latches_across_parallel_asr_and_speaker(lab):
    opened = []

    @asynccontextmanager
    async def speaker(usage):
        opened.append("speaker")
        yield None

    lab.provider.speaker = speaker
    lab.full.side_effect = [AgentHubError("FORBIDDEN", "denied", 403), None, None]
    assert _turn(lab) == [{"type": "error", "code": "VOICE_UNAVAILABLE"}]
    assert opened + lab.provider.calls == []
    lab.ledger.abort_setup.assert_awaited_once_with(lab.ledger.reserve.return_value)
    lab.ledger.finish.assert_not_awaited()


def test_cancel_with_a_queued_segment_settles_once_without_a_second_tts(lab):
    spoken = []
    released = asyncio.Event()

    @asynccontextmanager
    async def speaker(usage):
        async def speak(text):
            spoken.append(text)
            try:
                yield PCM
                async with asyncio.timeout(3):
                    await asyncio.Event().wait()
            finally:
                released.set()

        yield speak

    lab.provider.speaker = speaker
    first = "先观察等待关系。"
    lab.provider.answer = first + "再检查资源之间是否构成循环等待。"
    with lab.open() as ws:
        route.start(ws)
        assert route.until(ws, "answer")["text"] == first
        pair = [ws.receive(), ws.receive()]
        assert [p["bytes"] for p in pair if "bytes" in p] == [PCM]
        assert [json.loads(p["text"])["text"] for p in pair if "text" in p] == [lab.provider.answer]
        ws.send_json({"type": "cancel"})
        route.until(ws, "cancelled")
    assert spoken == [first] and released.is_set()
    lab.ledger.reserve.assert_awaited_once()
    receipt = route.result(lab, "CANCELLED")
    assert receipt["estimated_cny"] is None and not receipt["metrics"]["usage_complete"]
    assert receipt["metrics"]["tts_started"] == 1
    assert receipt["metrics"]["tts_finished"] == 0


@pytest.mark.asyncio
async def test_shared_provider_cancel_one_stream_preserves_other_usage_and_pcm():
    stats = [TurnStats(), TurnStats()]
    packets = [[], []]
    answers = ["先检查等待关系。", "要固定加锁顺序。"]
    calls = [[], []]
    both = asyncio.Barrier(2)
    closed = []
    waiting = asyncio.Event()

    def owner(usage):
        if usage is stats[0].usage:
            return 0
        assert usage is stats[1].usage
        return 1

    class Shared:
        async def recognize(self, frames, usage):
            i = owner(usage)
            assert [chunk async for chunk in frames] == [PCM * (i + 1)]
            usage.asr_seconds = i + 1
            return "如何避免死锁？"

        async def generate(self, messages, *, purpose, max_tokens, usage):
            i = owner(usage)
            calls[i].append(purpose)
            usage.expert_in, usage.expert_out = 101 + i, 20 + i
            yield answers[i]

        @asynccontextmanager
        async def speaker(self, usage):
            i = owner(usage)

            async def speak(text):
                calls[i].append(text)
                await both.wait()
                if not i:
                    waiting.set()
                    await asyncio.Event().wait()
                usage.tts_characters = len(text)
                yield PCM * (i + 1)

            try:
                yield speak
            finally:
                closed.append(i)

    provider = Shared()

    async def run(i):
        async def frames():
            yield PCM * (i + 1)

        async def emit(packet):
            packets[i].append(packet)

        return await run_turn(
            provider=provider,
            frames=frames(),
            emit=emit,
            stats=stats[i],
            lookup=lambda _: [],
        )

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        one, two = (tasks.create_task(run(i)) for i in range(2))
        await waiting.wait()
        one.cancel()
    assert one.cancelled() and two.result() == answers[1]
    assert sorted(closed) == [0, 1]
    for i, result in enumerate(stats):
        assert calls[i] == ["expert", answers[i]]
        assert answers[1 - i] not in str(packets[i])
        assert result.usage.asr_seconds == i + 1
        assert result.usage.expert_in == 101 + i
        cost = estimate(result.usage, classifier=False, expert=True)
        assert (cost is not None) == bool(i)
    assert [p for p in packets[0] if isinstance(p, bytes)] == []
    assert [p for p in packets[1] if isinstance(p, bytes)] == [PCM * 2]
