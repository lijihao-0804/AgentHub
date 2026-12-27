"""Offline W9 races. Synthetic sockets and provider events only."""

import asyncio
from contextlib import aclosing, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import WebSocketDisconnect

from apps.api import voice_service
from apps.api.routes import voice
from packages.voice import duplex
from packages.voice.contracts import TurnStats, Usage, VoiceError
from packages.voice.profile import estimate
from tests.unit import test_voice_provider as base
from tests.voice_fake import FakeProvider

adapter = base.adapter
tls = base.tls
pytestmark = pytest.mark.asyncio


def _begin_panel(grant):
    timer = SimpleNamespace(cancelled=lambda: False)
    return SimpleNamespace(timer=timer, running=None, practice=None), None


@pytest.fixture
def channel(monkeypatch):
    for module in (voice, voice_service):
        monkeypatch.setattr(module, "recheck_voice", AsyncMock())
    monkeypatch.setattr(voice, "recheck_delivery", AsyncMock())
    queue = asyncio.Queue()
    queue.put_nowait({"type": "websocket.receive", "bytes": bytes(3200)})
    queue.put_nowait({"type": "websocket.receive", "text": '{"type":"commit"}'})
    ws = SimpleNamespace(
        receive=queue.get,
        send_json=AsyncMock(),
        send_bytes=AsyncMock(),
        queue=queue,
        app=SimpleNamespace(state=SimpleNamespace()),
    )
    return voice.Media(ws, SimpleNamespace(thread_id=uuid4()), asyncio.Event())


def interrupt(channel, cause):
    if cause == "revoke":
        channel.stop.set()
    elif cause == "cancel":
        channel.ws.queue.put_nowait({"type": "websocket.receive", "text": '{"type":"cancel"}'})
    else:
        channel.ws.queue.put_nowait({"type": "websocket.disconnect"})


@pytest.mark.parametrize("phase", ["asr", "expert", "tts"])
@pytest.mark.parametrize("cause", ["cancel", "disconnect", "revoke"])
async def test_late_provider_result(channel, phase, cause):
    closed = asyncio.Event()

    async def late():
        interrupt(channel, cause)
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # A vendor bridge draining its last already-buffered result.
            return

    class Provider(FakeProvider):
        async def recognize(self, frames, usage):
            await super().recognize(frames, usage)
            if phase == "asr":
                await late()
            if phase == "expert":
                return "什么是死锁？"
            return "下一题"

        async def generate(self, messages, *, purpose, max_tokens, usage):
            assert purpose == "expert"
            await late()
            yield "晚到的回答。"

        @asynccontextmanager
        async def speaker(self, usage):
            async def speak(text):
                if phase == "tts":
                    await late()
                yield b"\x01\x02"

            try:
                yield speak
            finally:
                closed.set()

    error = WebSocketDisconnect if cause == "disconnect" else VoiceError
    async with asyncio.timeout(2), aclosing(channel):
        with pytest.raises(error) as caught:
            await channel.run(Provider(), None)
    if cause != "disconnect":
        assert caught.value.code == ("revoked" if cause == "revoke" else "cancelled")
    assert closed.is_set()
    assert not channel.ws.send_bytes.await_count
    kinds = [call.args[0]["type"] for call in channel.ws.send_json.await_args_list]
    assert (
        kinds
        == {
            "asr": ["ready"],
            "expert": ["ready", "transcript"],
            "tts": ["ready", "transcript", "answer"],
        }[phase]
    )


@pytest.mark.parametrize("cause", ["cancel", "disconnect", "revoke"])
@pytest.mark.parametrize("window", ["settlement", "done"])
async def test_late_stop_suppresses_done(channel, monkeypatch, cause, window):
    @asynccontextmanager
    async def watch(ws, grant):
        yield channel.stop

    history = SimpleNamespace(begin=_begin_panel, finish=Mock())
    monkeypatch.setattr(voice, "watch_voice", watch)
    monkeypatch.setattr(voice, "questions", lambda app: history)

    async def finish(turn_id, **fields):
        assert fields["status"] == "SUCCEEDED"
        if window == "settlement":
            interrupt(channel, cause)
            await asyncio.sleep(0)
        return fields["status"]

    sent = []

    async def send(message):
        if message["type"] == "done" and window == "done":
            interrupt(channel, cause)
            await asyncio.Future()
        sent.append(message["type"])

    channel.ws.send_json = send
    ledger = SimpleNamespace(finish=AsyncMock(side_effect=finish))
    async with asyncio.timeout(2):
        await voice._serve(channel.ws, channel.grant, FakeProvider(text="下一题"), ledger, uuid4())
    ledger.finish.assert_awaited_once()
    history.finish.assert_not_called()
    assert sent[:3] == ["ready", "transcript", "answer"]
    assert sent[3:] == {"cancel": ["cancelled"], "disconnect": [], "revoke": ["error"]}[cause]


async def test_asgi_cancellation_drains_one_settlement(channel, monkeypatch):
    started, release, committed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def watch(ws, grant):
        yield channel.stop

    async def settle(turn_id, **fields):
        started.set()
        await release.wait()
        committed.set()
        return fields["status"]

    history = SimpleNamespace(begin=_begin_panel, finish=Mock())
    monkeypatch.setattr(voice, "watch_voice", watch)
    monkeypatch.setattr(voice, "questions", lambda app: history)
    ledger = SimpleNamespace(finish=AsyncMock(side_effect=settle))
    interrupt(channel, "cancel")
    async with asyncio.timeout(2):
        task = asyncio.create_task(
            voice._serve(channel.ws, channel.grant, FakeProvider(), ledger, uuid4())
        )
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert committed.is_set()
    ledger.finish.assert_awaited_once()
    assert ledger.finish.await_args.kwargs["status"] == "CANCELLED"
    history.finish.assert_not_called()


async def test_shared_adapter_one_cancel_other_finishes(adapter):
    service, sockets = adapter
    a, b = Usage(), Usage()
    async with service.speaker(a) as first, service.speaker(b) as second:
        left, right = sockets
        pending = asyncio.create_task(base.collect(first("甲")))
        async with asyncio.timeout(1):
            while not any(e["type"] == "input_text_buffer.commit" for e in left.sent):
                await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        left.audio("same", characters=10)
        right.audio("same", characters=2)
        assert await base.collect(second("乙")) == [b"\x01\x02"]
        with pytest.raises(VoiceError, match="voice_speaker_unavailable"):
            await base.collect(first("丙"))
    assert left.closed and right.closed and not service._asr_closes
    assert not a.complete and not a.tts_characters
    assert b.complete and b.tts_characters == 2


async def test_outlier_receipt_cannot_release_reservation(channel):
    usage = channel.stats.usage
    usage.asr_seconds = 30
    usage.tts_characters = 6000  # synthetic receipt outlier, not a provider price claim
    observed = estimate(usage, classifier=False, expert=False)
    assert observed > 0.60
    metrics, amount = channel.receipt("cancelled", None)
    assert amount == observed and not metrics["usage_complete"]
    assert metrics["tts_characters"] == 6000


async def test_unused_foreground_still_needs_receipt(channel):
    stats = channel.stats
    stats.foreground_called = True
    stats.foreground_used = False
    stats.usage.asr_seconds = 1
    stats.usage.tts_characters = 5
    metrics, amount = channel.receipt(None, None)
    assert amount is None and not metrics["usage_complete"]
    stats.usage.foreground_in = 100
    stats.usage.foreground_out = 8
    metrics, amount = channel.receipt(None, None)
    assert metrics["usage_complete"] and amount > estimate(
        Usage(asr_seconds=1, tts_characters=5), classifier=False, expert=False
    )


async def test_cancel_while_tts_close_in_flight(adapter):
    service, sockets = adapter
    closing = asyncio.Event()
    resume = asyncio.Event()
    usage = Usage()

    async def run():
        async with service.speaker(usage) as speak:
            (ws,) = sockets
            original = ws.close

            async def slow_close():
                closing.set()
                await resume.wait()
                await original()

            ws.close = slow_close
            ws.audio("one", characters=2)
            await base.collect(speak("甲"))

    async with asyncio.timeout(2):
        task = asyncio.create_task(run())
        await closing.wait()
        task.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not service._asr_closes
    assert sockets[0].closed


@pytest.mark.parametrize("cause", ["cancel", "disconnect", "revoke"])
async def test_interrupt_while_ready_blocked(channel, monkeypatch, cause):
    started = asyncio.Event()
    release = asyncio.Event()

    @asynccontextmanager
    async def watch(ws, grant):
        yield channel.stop

    async def send(message):
        if message["type"] == "ready":
            started.set()
            await release.wait()

    monkeypatch.setattr(voice, "watch_voice", watch)
    monkeypatch.setattr(voice, "questions", lambda app: SimpleNamespace(begin=_begin_panel))
    channel.ws.send_json = send
    ledger = SimpleNamespace(finish=AsyncMock(return_value="CANCELLED"))
    provider = FakeProvider()
    async with asyncio.timeout(2):
        task = asyncio.create_task(
            voice._serve(channel.ws, channel.grant, provider, ledger, uuid4())
        )
        await started.wait()
        interrupt(channel, cause)
        done, _ = await asyncio.wait([task], timeout=0.5)
        release.set()
        await task
    ledger.finish.assert_awaited_once()
    assert ledger.finish.await_args.kwargs["status"] == "CANCELLED"
    assert not provider.calls
    assert done


async def test_foreground_revocation_after_first_expert_chunk():
    first = asyncio.Event()
    denied = asyncio.Event()

    class Provider:
        async def generate(self, *args, **kwargs):
            await first.wait()
            denied.set()
            raise VoiceError("revoked")
            yield  # pragma: no cover

    async def expert():
        yield "第一段。"
        await denied.wait()
        yield "第二段。"

    seen = []
    async with asyncio.timeout(2), aclosing(expert()) as source:
        relay = duplex.relay(
            Provider(), "什么是死锁？", source, TurnStats(), lambda key: None, enabled=True
        )
        async with aclosing(relay):
            with pytest.raises(VoiceError, match="revoked"):
                async for _, chunk in relay:
                    seen.append(chunk)
                    first.set()
    assert denied.is_set()
    assert seen == ["第一段。"]
