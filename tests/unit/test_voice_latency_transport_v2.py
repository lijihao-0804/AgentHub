"""Deterministic duplex races with the real route, orchestrator and synthetic audio."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from apps.api import voice_service
from apps.api.routes import voice
from packages.voice.contracts import MAX_INPUT_BYTES
from tests.voice_fake import FakeProvider

pytestmark = pytest.mark.asyncio
PCM = b"\x08\x00" * 1600


class Socket:
    """Pre-buffered ASGI reads can complete without yielding to the turn supervisor."""

    def __init__(self):
        self.app = SimpleNamespace()
        self.inbox = asyncio.Queue()
        self.sent = []
        self.first_pcm = asyncio.Event()
        self.stop = asyncio.Event()

    def push(self, *frames):
        for item in frames:
            if item is None:
                event = {"type": "websocket.disconnect"}
            elif isinstance(item, bytes):
                event = {"type": "websocket.receive", "bytes": item}
            else:
                event = {"type": "websocket.receive", "text": json.dumps(item)}
            self.inbox.put_nowait(event)

    async def receive(self):
        return await self.inbox.get()

    async def send_json(self, obj):
        self.sent.append(obj["type"])

    async def send_bytes(self, data):
        self.sent.append("pcm")
        self.first_pcm.set()


@pytest.fixture
def turn(monkeypatch):
    ws = Socket()
    provider = FakeProvider()
    panel = SimpleNamespace(timer=SimpleNamespace(cancelled=lambda: False), running=None)
    history = SimpleNamespace(begin=lambda grant: (panel, None), finish=Mock())
    ledger = SimpleNamespace(finish=AsyncMock(side_effect=lambda _, **kw: kw["status"]))

    @asynccontextmanager
    async def watch(socket, grant):
        yield ws.stop

    monkeypatch.setattr(voice, "watch_voice", watch)
    monkeypatch.setattr(voice, "questions", lambda app: history)
    monkeypatch.setattr(voice, "recheck_voice", AsyncMock())
    monkeypatch.setattr(voice, "recheck_delivery", AsyncMock())
    monkeypatch.setattr(voice_service, "recheck_voice", AsyncMock())

    async def serve():
        grant = SimpleNamespace(thread_id="synthetic")
        await voice._serve(ws, grant, provider, ledger, "test-turn")
        ledger.finish.assert_awaited_once()
        receipt = ledger.finish.await_args.kwargs
        if receipt["status"] != "SUCCEEDED":
            history.finish.assert_not_called()
            assert receipt["estimated_cny"] is None
            assert "done" not in ws.sent
        return receipt["metrics"]

    return SimpleNamespace(ws=ws, provider=provider, serve=serve)


async def test_immediate_cancel_no_new_provider_work_after_read(turn):
    order = []
    ws = turn.ws
    receive = ws.receive
    recognize = turn.provider.recognize
    speaker = turn.provider.speaker

    async def read_cancel():
        event = await receive()
        order.append("cancel")
        return event

    async def asr(frames, usage):
        order.append("asr")
        return await recognize(frames, usage)

    @asynccontextmanager
    async def prepare(usage):
        order.append("speaker")
        async with speaker(usage) as speech:
            yield speech

    ws.receive = read_cancel
    turn.provider.recognize = asr
    turn.provider.speaker = prepare
    ws.push({"type": "cancel"})
    metrics = await asyncio.wait_for(turn.serve(), 2)
    assert metrics["failure_code"] == "cancelled"
    assert ws.sent == ["ready", "cancelled"]
    assert order[-1] == "cancel", order


@pytest.mark.parametrize(
    ("last", "failure", "expected"),
    [
        ({"type": "cancel"}, "cancelled", ["ready", "cancelled"]),
        (None, "disconnect", ["ready"]),
        (PCM, "protocol", ["ready", "error"]),
        ({"type": "commit"}, "protocol", ["ready", "error"]),
    ],
    ids=["cancel", "disconnect", "late-pcm", "duplicate-commit"],
)
async def test_buffered_terminal_frame_closes_dispatch_before_asr_drain(
    turn, last, failure, expected
):
    turn.ws.push(PCM, {"type": "commit"}, last)
    metrics = await asyncio.wait_for(turn.serve(), 2)
    assert metrics["failure_code"] == failure
    assert (turn.ws.sent, set(turn.provider.calls) - {"asr"}) == (expected, set())


async def test_cold_asr_accepts_over_six_seconds_then_drains_exact_pcm_and_commit(turn):
    # Hold the recognizer until even the commit has arrived. Prebuffering
    # exercises the backlog without a real-time sleep between frames.
    commit_read = asyncio.Event()
    receive = turn.ws.receive
    recognize = turn.provider.recognize
    expected = [i.to_bytes(2, "little") * 320 for i in range(350)]  # 7 s of PCM16
    observed = []

    async def read():
        event = await receive()
        if event.get("text"):
            commit_read.set()
        return event

    async def cold(frames, usage):
        await commit_read.wait()

        async def capture():
            async for data in frames:
                observed.append(data)
                yield data

        return await recognize(capture(), usage)

    turn.ws.receive = read
    turn.provider.recognize = cold
    turn.ws.push(*expected, {"type": "commit", "endpoint_ms": 21})
    metrics = await asyncio.wait_for(turn.serve(), 3)
    assert observed == expected
    assert metrics["input_bytes"] == 7 * 16000 * 2
    assert metrics["endpoint_ms"] == 21 and turn.ws.sent[-1] == "done"


@pytest.mark.parametrize("cancel", [False, True])
async def test_full_asr_queue_cannot_publish_a_rejected_commit(turn, cancel):
    closed = asyncio.Event()
    started = asyncio.Event()

    async def blocked(frames, usage):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    turn.provider.recognize = blocked
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        task = group.create_task(turn.serve())
        await started.wait()
        turn.ws.push(*([PCM[:640]] * voice._ASR_QUEUE_FRAMES))
        turn.ws.push({"type": "cancel"} if cancel else {"type": "commit", "endpoint_ms": 123})
    metrics = task.result()
    assert closed.is_set()
    assert metrics["failure_code"] == ("cancelled" if cancel else "protocol")
    assert "endpoint_ms" not in metrics


@pytest.mark.parametrize("size", [2, 640, 3200])
@pytest.mark.parametrize("cancel", [False, True])
async def test_stalled_consumer_is_bounded_by_frame_count_and_pcm_duration(turn, size, cancel):
    consumed = asyncio.Event()
    closed = asyncio.Event()

    async def stalled(frames, usage):
        try:
            assert await anext(frames) == PCM
            consumed.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    turn.provider.recognize = stalled
    turn.ws.push(PCM)
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        task = group.create_task(turn.serve())
        await consumed.wait()
        capacity = min(400, 8 * 16000 * 2 // size)
        turn.ws.push(*([bytes(size)] * capacity))
        turn.ws.push({"type": "cancel"} if cancel else bytes(size))
    metrics = task.result()
    assert closed.is_set()
    assert metrics["failure_code"] == ("cancelled" if cancel else "protocol")
    assert turn.ws.sent == ["ready", "cancelled" if cancel else "error"]
    assert metrics["output_bytes"] == 0 and "endpoint_ms" not in metrics


@pytest.mark.parametrize("extra", [False, True])
async def test_draining_frees_buffer_but_never_resets_thirty_second_limit(extra):
    ws = Socket()
    media = voice.Media(ws, None, ws.stop)
    async with asyncio.timeout(2):
        reader = asyncio.create_task(media.receive())
        source = media.frames()
        try:
            for _ in range(30 * 10):
                ws.push(PCM)
                assert await anext(source) == PCM
            assert media.input_size == MAX_INPUT_BYTES == 30 * 16000 * 2
            if extra:
                ws.push(b"\x01\x00")
                with pytest.raises(voice.VoiceError, match="protocol"):
                    await reader
                assert media.committed is None
            else:
                ws.push({"type": "commit"})
                with pytest.raises(StopAsyncIteration):
                    await anext(source)
                ws.push({"type": "cancel"})
                assert await reader == "cancelled"
                assert media.committed is not None
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            await source.aclose()


async def test_playback_received_after_revocation_is_not_measurement(turn):
    ws = turn.ws
    ws.push(PCM, {"type": "commit"})
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        task = group.create_task(turn.serve())
        await ws.first_pcm.wait()
        sent = list(ws.sent)
        ws.stop.set()
        ws.push({"type": "playback", "first_sound_ms": 12}, {"type": "cancel"})
    metrics = task.result()
    assert metrics["failure_code"] == "revoked"
    assert ws.sent == [*sent, "error"]
    assert "first_sound_ms" not in metrics
    assert "local_silence_ms" not in metrics


@pytest.mark.parametrize("reason", ["cancelled", "revoked", "protocol", "disconnect"])
async def test_interrupt_pending_first_send_without_claiming_delivery(turn, reason):
    ws = turn.ws
    pending = asyncio.Event()
    released = asyncio.Event()

    async def blocked(data):
        pending.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    ws.send_bytes = blocked
    ws.push(PCM, {"type": "commit", "endpoint_ms": 0})
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        task = group.create_task(turn.serve())
        await pending.wait()
        if reason == "revoked":
            ws.stop.set()
        elif reason == "protocol":
            ws.push({"type": "playback", "first_sound_ms": 0})
        else:
            ws.push(None if reason == "disconnect" else {"type": "cancel"})
    metrics = task.result()
    assert released.is_set()
    assert metrics["failure_code"] == reason
    assert metrics["endpoint_ms"] == 0
    assert metrics["output_bytes"] == 0
    assert not {"server_audio_ms", "first_sound_ms", "local_silence_ms"} & metrics.keys()


@pytest.mark.parametrize("value", [True, 1.0, "1", None, -1, 10001])
async def test_invalid_endpoint_report_never_enters_ledger(turn, value):
    turn.ws.push(PCM, {"type": "commit", "endpoint_ms": value})
    metrics = await asyncio.wait_for(turn.serve(), 2)
    assert metrics["failure_code"] == "protocol"
    assert "endpoint_ms" not in metrics
    assert turn.ws.sent == ["ready", "error"]


async def test_timeout_in_first_pcm_closes_both_directions(turn):
    ws = turn.ws
    reader_closed = asyncio.Event()
    synth_closed = asyncio.Event()
    receive = ws.receive

    async def read():
        try:
            return await receive()
        except asyncio.CancelledError:
            reader_closed.set()
            raise

    @asynccontextmanager
    async def speaker(usage):
        async def stream(text):
            try:
                yield PCM
                pytest.fail("synthesis resumed after a timed-out send")
            finally:
                synth_closed.set()

        yield stream

    async def expired(data):
        async with asyncio.timeout(0):
            await asyncio.Event().wait()

    turn.provider.speaker = speaker
    ws.receive = read
    ws.send_bytes = expired
    ws.push(PCM, {"type": "commit"})
    metrics = await asyncio.wait_for(turn.serve(), 2)
    assert metrics["failure_code"] == "timeout"
    assert reader_closed.is_set() and synth_closed.is_set()
    assert ws.sent[-1] == "error"
    assert metrics["output_bytes"] == 0
    assert not {"server_audio_ms", "first_sound_ms", "endpoint_ms"} & metrics.keys()


@pytest.mark.parametrize("action", ["cancel", "revoke", "playback", "missing"])
async def test_short_reply_after_last_pcm_before_terminal(turn, action):
    """End synthesis in one packet. A pending receiver must still observe interruption."""
    ws = turn.ws
    turn.provider.answer = "线程之间存在循环等待。"
    synthesis_done = asyncio.Event()

    @asynccontextmanager
    async def speaker(usage):
        async def stream(text):
            yield PCM

        yield stream
        synthesis_done.set()

    turn.provider.speaker = speaker
    ws.push(PCM, {"type": "commit", "endpoint_ms": 10000})
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        task = group.create_task(turn.serve())
        await synthesis_done.wait()
        assert ws.sent[-1] == "pcm"
        if action == "revoke":
            ws.stop.set()
        elif action == "cancel":
            ws.push({"type": "mute", "local_silence_ms": 9}, {"type": "cancel"})
        elif action == "playback":
            ws.push({"type": "playback", "first_sound_ms": 62})
    metrics = task.result()
    assert metrics["endpoint_ms"] == 10000
    assert metrics.get("local_silence_ms") == (9 if action == "cancel" else None)
    assert metrics.get("first_sound_ms") == (62 if action == "playback" else None)
    assert ws.sent[-1] == {"cancel": "cancelled", "revoke": "error"}.get(action, "done")
    assert metrics.get("failure_code") == {"cancel": "cancelled", "revoke": "revoked"}.get(action)


async def test_revoked_eof_cannot_authorize_recognizer_commit():
    ws = Socket()
    media = voice.Media(ws, None, ws.stop)
    media.queue.put_nowait(PCM)
    media.queue.put_nowait(None)
    source = media.frames()
    assert await anext(source) == PCM
    ws.stop.set()
    with pytest.raises(voice.VoiceError, match="revoked"):
        await anext(source)


async def test_cancel_during_final_authorization_prevents_success(turn, monkeypatch):
    ws = turn.ws
    finished = asyncio.Event()

    @asynccontextmanager
    async def speaker(usage):
        async def stream(text):
            yield PCM

        yield stream
        finished.set()

    async def check(*args):
        if finished.is_set():
            if "cancelled" not in ws.sent:
                ws.push({"type": "cancel"})
            await asyncio.sleep(0)

    monkeypatch.setattr(voice, "recheck_voice", check)
    turn.provider.speaker = speaker
    ws.push(PCM, {"type": "commit"})
    metrics = await asyncio.wait_for(turn.serve(), 2)
    assert metrics["failure_code"] == "cancelled"
    assert ws.sent[-1] == "cancelled"
