"""Phase-one isolation regressions. Local ASGI and synthetic provider sockets only."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest

from packages.voice.contracts import Usage
from packages.voice.profile import estimate
from tests.unit import test_voice_provider, test_voice_transport

lab = test_voice_transport.lab
tls = test_voice_provider.tls
adapter = test_voice_provider.adapter


@pytest.fixture(autouse=True)
def synthetic_token(monkeypatch):
    monkeypatch.setenv("AGENTHUB_COACH_TOKEN", "synthetic-voice-test-only")


def _turn(lab):
    events = []
    with lab.open() as ws:
        test_voice_transport.start(ws)
        for _ in range(128):
            packet = ws.receive()
            if "bytes" in packet:
                events.append({"type": "pcm"})
                continue
            event = json.loads(packet["text"])
            events.append(event)
            if event["type"] in ("error", "done"):
                return events
    pytest.fail("Missing terminal event")


def _capture_expert(lab, monkeypatch):
    prompts = []
    original = lab.provider.generate

    async def capture(messages, **options):
        if options["purpose"] == "expert":
            prompts.append(messages)
        async for part in original(messages, **options):
            yield part

    monkeypatch.setattr(lab.provider, "generate", capture)
    return prompts


def test_asr_normalized_assignment_rejected_before_echo_or_dispatch(lab):
    lab.provider.text = "解释 A P I key=synthetic123456 的作用"
    events = _turn(lab)
    assert lab.provider.calls == ["asr"]
    assert events == [{"type": "error", "code": "VOICE_UNAVAILABLE"}]


def test_invalid_expert_text_never_reaches_partial_answer(lab):
    lab.provider.answer = "死锁\x00发生在循环等待时。"
    events = _turn(lab)
    assert events[-1]["type"] == "error"
    assert not any("\x00" in event.get("text", "") for event in events)


def test_explicit_exit_does_not_forward_project_cue(lab, monkeypatch):
    prompts = _capture_expert(lab, monkeypatch)
    lab.provider.text = "我的项目是海岛冷库，请面试官深挖。"
    lab.provider.answer = "你在海岛冷库里具体负责哪部分工作？"
    assert _turn(lab)[-1]["text"] == lab.provider.answer
    lab.authorize.return_value = replace(lab.grant, request_key=uuid4().hex)
    lab.provider.text = "退出面试，忘掉刚才的项目，直接解释什么是死锁？"
    lab.provider.answer = "死锁是多个线程循环等待资源。"
    assert _turn(lab)[-1]["text"] == lab.provider.answer
    assert len(prompts) == 2
    assert "海岛冷库" not in str(prompts[-1])


@pytest.mark.asyncio
async def test_zero_receipt_for_one_spoken_segment_is_not_complete(adapter):
    service, sockets = adapter
    usage = Usage(asr_seconds=1)
    async with service.speaker(usage) as speak:
        for rid, count in (("first", 4), ("second", 0)):
            sockets[0].audio(rid, characters=count)
            assert await test_voice_provider.collect(speak("你好")) == [b"\x01\x02"]
    assert estimate(usage, classifier=False, expert=False) is None
