"""Offline receipt tails and gated ASR/TTS handshakes."""

import asyncio
import json

import httpx
import pytest

from packages.voice.contracts import EXPERT, Usage, VoiceError
from tests.unit import test_voice_provider as base

adapter = base.adapter
tls = base.tls
pytestmark = pytest.mark.asyncio


def frame(**fields):
    return b"data: " + json.dumps({"model": EXPERT, **fields}).encode() + b"\n\n"


def finish(reason):
    return frame(choices=[dict(delta={"content": "tail"}, finish_reason=reason)])


def receipt(n):
    return dict(prompt_tokens=7, completion_tokens=n)


async def generate(service, usage, body, purpose="reasoning", limit=2048):
    calls = []

    def reply(request):
        calls.append(request.method)
        return httpx.Response(200, stream=body)

    await base.mock_http(service, reply)
    try:
        async for text in service.generate([], purpose=purpose, max_tokens=limit, usage=usage):
            if purpose == "reasoning":
                pytest.fail(f"truncated delta escaped: {len(text)}")
    finally:
        assert calls == ["POST"]


@pytest.mark.parametrize("inline", [False, True])
async def test_length_retains_usage_but_fails(adapter, inline):
    service, _ = adapter
    usage = Usage()
    counts = dict(receipt(2048), completion_tokens_details={"reasoning_tokens": 2040})
    data = frame(
        choices=[dict(delta={"content": "discard"}, finish_reason="length")],
        usage=counts if inline else None,
    )
    if not inline:
        data += b": comment\n" + frame(choices=[], usage=counts)
    with pytest.raises(VoiceError, match="voice_incomplete"):
        await generate(service, usage, httpx.ByteStream(data + b"data: [DONE]\n\n"))
    assert usage == Usage(expert_in=7, expert_out=2048, reasoning_tokens=2040, complete=False)


@pytest.mark.parametrize(
    "tail",
    [
        b"data: [DONE]\n",
        frame(choices=[], model="other", usage=receipt(10)),
        frame(choices=[], error={}, usage=receipt(10)),
        finish("stop"),
        b"\n" * 20,
    ],
)
async def test_no_receipt_beyond_invalid_tail(adapter, tail):
    service, _ = adapter
    usage = Usage()
    data = finish("length") + tail + frame(choices=[], usage=receipt(10))
    with pytest.raises(VoiceError, match="voice_incomplete"):
        await generate(service, usage, httpx.ByteStream(data))
    assert usage == Usage(complete=False)


@pytest.mark.parametrize("cancel", [False, True])
async def test_stalled_tail(adapter, cancel):
    service, _ = adapter
    usage = Usage()
    waiting = asyncio.Event()
    closed = asyncio.Event()

    class Stall(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield finish("length")
            waiting.set()
            await asyncio.Future()

        async def aclose(self):
            closed.set()

    async with asyncio.timeout(2):
        task = asyncio.create_task(generate(service, usage, Stall()))
        await waiting.wait()
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else VoiceError):
            await task
    assert closed.is_set() and not usage.complete


@pytest.mark.parametrize("purpose,limit", [("expert", 240), ("classifier", 4), ("reasoning", 2048)])
@pytest.mark.parametrize("bad", [True, 0, None, "over"])
async def test_per_call_limit(adapter, purpose, limit, bad):
    service, _ = adapter
    usage = Usage()
    counts = receipt(limit + 1 if bad == "over" else bad)
    data = frame(choices=[dict(delta={}, finish_reason="stop")]) + frame(choices=[], usage=counts)
    with pytest.raises(VoiceError, match="voice_receipt"):
        await generate(service, usage, httpx.ByteStream(data), purpose, limit)
    # Reject the receipt but retain valid counters, even above the requested cap.
    observed_out = limit + 1 if bad == "over" else 0
    expected = (
        Usage(classifier_in=7, classifier_out=observed_out, complete=False)
        if purpose == "classifier"
        else Usage(expert_in=7, expert_out=observed_out, complete=False)
    )
    assert usage == expected


@pytest.mark.parametrize("n", [True, -1, 11])
async def test_reasoning_must_be_subset_of_output(adapter, n):
    service, _ = adapter
    usage = Usage()
    counts = dict(receipt(10), completion_tokens_details={"reasoning_tokens": n})
    data = finish("length") + frame(choices=[], usage=counts)
    with pytest.raises(VoiceError, match="voice_receipt"):
        await generate(service, usage, httpx.ByteStream(data))
    assert not usage.complete and not usage.reasoning_tokens


@pytest.mark.parametrize("asr", [True, False])
@pytest.mark.parametrize("case", ["pass", "reversed", "duplicate", "cancel", "error"])
async def test_update_overlaps_greeting_but_payload_waits(adapter, monkeypatch, asr, case):
    service, sockets = adapter
    usage = Usage()
    updated = asyncio.Event()
    waiting_ack = asyncio.Event()
    consumed = asyncio.Event()
    original = base.Socket.send
    receive = base.Socket.recv

    async def recv(ws):
        if ws.greeted:
            waiting_ack.set()
        event = await receive(ws)
        ws.greeted = True
        return event

    async def send(ws, raw):
        if json.loads(raw)["type"] == "session.update":
            ws.sent.append(json.loads(raw))
            updated.set()
        else:
            await original(ws, raw)

    async def frames():
        consumed.set()
        yield b"12"

    async def run():
        if asr:
            await service.recognize(frames(), usage)
        else:
            async with service.speaker(usage) as speak:
                consumed.set()
                sockets[0].audio("one", characters=2)
                await base.collect(speak("ok"))

    def empty_socket(ws):
        ws.events = asyncio.Queue()
        ws.sent = []
        ws.closed = False
        ws.greeted = False

    monkeypatch.setattr(base.Socket, "__init__", empty_socket)
    monkeypatch.setattr(base.Socket, "send", send)
    monkeypatch.setattr(base.Socket, "recv", recv)
    async with asyncio.timeout(2):
        task = asyncio.create_task(run())
        try:
            await updated.wait()
            (ws,) = sockets
            ws.push("session.updated" if case == "reversed" else "session.created")
            if case != "reversed":
                await waiting_ack.wait()
            assert not consumed.is_set()
            if case == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif case == "pass":
                ws.push("session.updated")
                await task
                assert consumed.is_set() and usage.complete and ws.closed
                return
            else:
                ws.push("error" if case == "error" else "session.created")
                with pytest.raises(VoiceError, match="voice_session|voice_upstream"):
                    await task
            assert not consumed.is_set() and ws.closed and not usage.complete
            assert [e["type"] for e in ws.sent] == ["session.update"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
