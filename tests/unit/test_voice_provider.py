"""Offline provider protocol and turn isolation checks. No cloud credentials."""

import asyncio
import json
import ssl

import httpx
import pytest
import pytest_asyncio
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.http11 import Response

from packages.voice import provider as p
from packages.voice.contracts import ASR, EXPERT, MAX_INPUT_BYTES, TTS, Usage, VoiceError

HOST = "ws-lab.cn-beijing.maas.aliyuncs.com"


class Socket:
    def __init__(self):
        self.sent = []
        self.events = asyncio.Queue()
        self.closed = False
        self.model = None
        self.tls = None
        self.push("session.created")

    def push(self, kind, **fields):
        self.events.put_nowait(json.dumps({"type": kind, **fields}))

    async def recv(self):
        return await asyncio.wait_for(self.events.get(), 1)

    async def send(self, raw):
        event = json.loads(raw)
        self.sent.append(event)
        if event["type"] == "session.update":
            self.push("session.updated")
        elif event["type"] == "input_audio_buffer.commit":
            self.push(
                "conversation.item.input_audio_transcription.completed",
                transcript="最终",
                usage={"duration": 2},
            )

    async def close(self):
        self.closed = True

    def audio(self, rid, **usage):
        self.push("response.audio.delta", response_id=rid, delta="AQI=")
        self.push("response.done", response=dict(id=rid, status="completed", usage=usage))


@pytest.fixture(scope="module")
def tls():
    return ssl.create_default_context()


@pytest_asyncio.fixture
async def adapter(monkeypatch, tls):
    sockets = []

    async def dial(url, **kwargs):
        assert url in [f"wss://{HOST}/api-ws/v1/realtime?model={m}" for m in (ASR, TTS)]
        assert kwargs["proxy"] is None and kwargs["logger"].disabled
        assert kwargs["close_timeout"] == (0.08 if url.endswith(ASR) else 1)
        ws = Socket()
        ws.model = url.split("model=")[1]
        ws.tls = kwargs["ssl"]
        sockets.append(ws)
        return ws

    monkeypatch.setattr(p, "_Direct", dial)
    service = p.AliyunVoiceProvider(HOST, "st-synthetic")
    service._tls = tls
    try:
        yield service, sockets
    finally:
        await service.aclose()


@pytest.mark.parametrize(
    "host",
    [
        HOST + ":443",
        HOST + ".bad",
        HOST + "/",
        HOST + "@example.org",
        "ws-abc.cn-shanghai.maas.aliyuncs.com",
        HOST + "\n",
        "localhost",
    ],
)
def test_host(host):
    with pytest.raises(VoiceError, match="voice_host"):
        p.AliyunVoiceProvider(host, "unused")


def test_headers_and_redirect():
    with pytest.raises(VoiceError, match="voice_credential"):
        p.AliyunVoiceProvider(HOST, "invalid\r\nInjected: x")
    error = InvalidStatus(Response(302, "Found", Headers({"Location": "wss://example.org/"})))
    assert p._Direct("wss://" + HOST).process_redirect(error) is error


async def collect(stream):
    return [chunk async for chunk in stream]


@pytest.mark.asyncio
async def test_commit_at_eof(adapter):
    service, sockets = adapter
    usage = Usage()

    async def frames():
        yield b"12"
        assert sockets[0].sent[-1]["type"] == "input_audio_buffer.append"
        sockets[0].push("conversation.item.input_audio_transcription.text", text="临时")
        yield b"34"

    assert await service.recognize(frames(), usage) == "最终"
    assert usage.asr_seconds == 2 and usage.complete
    (ws,) = sockets
    assert ws.closed and [x["type"] for x in ws.sent] == [
        "session.update",
        "input_audio_buffer.append",
        "input_audio_buffer.append",
        "input_audio_buffer.commit",
        "session.finish",
    ]
    assert ws.sent[0]["session"]["turn_detection"] is None


async def _frames():
    yield b"12"


@pytest.mark.asyncio
async def test_parallel_dials_only_share_verified_tls_settings(adapter):
    service, sockets = adapter
    service._tls = None

    async def speaker(usage):
        async with service.speaker(usage):
            pass

    usages = [Usage(), Usage()]
    await asyncio.gather(
        *(speaker(u) for u in usages), *(service.recognize(_frames(), u) for u in usages)
    )
    assert sorted(s.model for s in sockets) == sorted([ASR, TTS] * 2)
    assert len({id(s) for s in sockets}) == 4
    assert all(s.closed and s.tls is service._tls for s in sockets)
    assert service._tls.check_hostname and service._tls.verify_mode == ssl.CERT_REQUIRED
    assert not service._asr_closes


@pytest.mark.asyncio
async def test_first_audio_does_not_wait_for_asr_close_or_tts_receipt(adapter):
    service, sockets = adapter
    usage = Usage()
    release = asyncio.Event()
    closing = asyncio.Event()
    heard = asyncio.Event()

    async def frames():
        ws = sockets[-1]
        close = ws.close

        async def slow_close():
            assert ws.sent[-1]["type"] == "session.finish"
            closing.set()
            await release.wait()
            await close()

        ws.close = slow_close
        yield b"12"

    async def turn():
        async with service.speaker(usage) as speak:
            tts = sockets[0]
            assert await service.recognize(frames(), usage) == "最终"
            assert usage == Usage(asr_seconds=2)
            assert [e["type"] for e in tts.sent] == ["session.update"]
            tts.push("response.audio.delta", response_id="a", delta="AQI=")
            audio = speak("第一句")
            assert await anext(audio) == b"\x01\x02"
            heard.set()
            assert await collect(audio) == []

    task = asyncio.create_task(turn())
    try:
        await asyncio.wait_for(heard.wait(), 1)
        assert closing.is_set() and not sockets[1].closed
        assert usage.tts_characters == 0
        tts = sockets[0]
        assert [e["type"] for e in tts.sent[1:]] == [
            "input_text_buffer.append",
            "input_text_buffer.commit",
        ]
        tts.push(
            "response.done", response=dict(id="a", status="completed", usage={"characters": 3})
        )
        async with asyncio.timeout(1):
            while not tts.closed:
                await asyncio.sleep(0)
        assert usage == Usage(asr_seconds=2, tts_characters=3)
        assert not task.done()
    finally:
        release.set()
        await asyncio.wait_for(task, 1)
    assert all(s.closed for s in sockets) and not service._asr_closes


@pytest.mark.asyncio
async def test_cancelling_turn_exit_still_joins_asr_close(adapter):
    service, sockets = adapter
    usage = Usage()
    release = asyncio.Event()
    tts_closed = asyncio.Event()

    async def frames():
        ws = sockets[-1]
        close = ws.close

        async def slow_close():
            await release.wait()
            await close()

        ws.close = slow_close
        yield b"12"

    async def turn():
        async with service.speaker(usage):
            tts = sockets[0]
            close = tts.close

            async def notify():
                await close()
                tts_closed.set()

            tts.close = notify
            await service.recognize(frames(), usage)

    task = asyncio.create_task(turn())
    try:
        await asyncio.wait_for(tts_closed.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
    assert all(s.closed for s in sockets) and not service._asr_closes
    assert not usage.complete and usage.asr_seconds == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed", [False, True])
async def test_asr_close_error_is_observed_and_sanitized(adapter, delayed):
    service, sockets = adapter
    usage = Usage()
    release = asyncio.Event()

    async def frames():
        async def fail():
            if delayed:
                await asyncio.wait_for(release.wait(), 1)
            raise TimeoutError("private")

        sockets[-1].close = fail
        yield b"12"

    with pytest.raises(VoiceError, match="^voice_close_timeout$"):
        async with service.speaker(usage):
            assert await service.recognize(frames(), usage) == "最终"
            assert delayed
            release.set()
    assert not usage.complete and usage.asr_seconds == 2
    assert not service._asr_closes


@pytest.mark.asyncio
async def test_early_final_cancels_open_input_without_commit(adapter):
    service, sockets = adapter
    usage = Usage()

    async def frames():
        yield b"12"
        sockets[-1].push("conversation.item.input_audio_transcription.completed", transcript="早")
        await asyncio.Future()

    async with service.speaker(usage):
        with pytest.raises(VoiceError, match="voice_early_final"):
            await asyncio.wait_for(service.recognize(frames(), usage), 1)
        assert sockets[-1].closed
        assert [e["type"] for e in sockets[-1].sent] == [
            "session.update",
            "input_audio_buffer.append",
        ]
    assert not usage.complete


@pytest.mark.asyncio
async def test_cancel_during_commit_drain_retains_completed_receipt(adapter):
    service, sockets = adapter
    usage = Usage()

    async def frames():
        ws = sockets[-1]
        send = ws.send

        async def slow_send(raw):
            await send(raw)
            if json.loads(raw)["type"] == "input_audio_buffer.commit":
                await asyncio.Future()

        ws.send = slow_send
        yield b"12"

    task = asyncio.create_task(service.recognize(frames(), usage))
    try:
        async with asyncio.timeout(1):
            while not usage.asr_seconds:
                await asyncio.sleep(0)
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert sockets[0].closed and not usage.complete and usage.asr_seconds == 2
    assert [e["type"] for e in sockets[0].sent].count("input_audio_buffer.commit") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame", [b"", b"x", bytes(MAX_INPUT_BYTES + 2)], ids=["empty", "odd", "too_long"]
)
async def test_reject_pcm(adapter, frame):
    service, sockets = adapter

    async def frames():
        yield frame

    with pytest.raises(VoiceError):
        await service.recognize(frames(), Usage())
    assert sockets[0].closed and len(sockets[0].sent) == 1


@pytest.mark.asyncio
async def test_abort_upload(adapter):
    service, sockets = adapter
    started = asyncio.Event()
    ended = asyncio.Event()
    usage = Usage()

    async def frames():
        try:
            yield b"12"
            started.set()
            await asyncio.Future()
        finally:
            ended.set()

    task = asyncio.create_task(service.recognize(frames(), usage))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set() and sockets[0].closed and not usage.complete
    assert sockets[0].sent[-1]["type"] == "input_audio_buffer.append"


@pytest.mark.asyncio
async def test_segments_and_turns(adapter):
    service, sockets = adapter
    usage = Usage()
    async with service.speaker(usage) as speak:
        (first,) = sockets
        assert first.sent[0]["session"]["sample_rate"] == 24000
        for rid in ("a", "b"):
            first.audio(rid, characters=2)
            assert await collect(speak("你好")) == [b"\x01\x02"]
    assert first.closed and usage.tts_characters == 4 and usage.complete
    with pytest.raises(VoiceError):
        await collect(speak("旧"))
    other = Usage()
    async with service.speaker(other) as speak:
        assert len(sockets) == 2
        sockets[1].audio("a")
        await collect(speak("新"))
    assert not other.complete and usage.complete


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,code",
    [
        (TimeoutError("private"), "voice_tts_timeout"),
        (ConnectionClosedError(None, None), "voice_tts_disconnected"),
        (ValueError("private"), "voice_tts"),
    ],
)
async def test_second_segment_failure_no_retry(adapter, failure, code):
    service, sockets = adapter
    usage = Usage()

    async def fail():
        raise failure

    async with service.speaker(usage) as speak:
        (ws,) = sockets
        ws.audio("first", characters=2)
        assert await collect(speak("首段")) == [b"\x01\x02"]
        ws.recv = fail
        with pytest.raises(VoiceError) as error:
            await collect(speak("次段"))
        assert error.value.code == code
        with pytest.raises(VoiceError, match="voice_speaker_unavailable"):
            await collect(speak("第三段"))
    assert ws.closed and len(sockets) == 1
    assert sum(e["type"] == "input_text_buffer.commit" for e in ws.sent) == 2
    assert usage.tts_characters == 2 and not usage.complete


@pytest.mark.asyncio
async def test_interrupted_segment(adapter):
    service, sockets = adapter
    usage = Usage()
    async with service.speaker(usage) as speak:
        sockets[0].audio("a", characters=3)
        stream = speak("第一段")
        await anext(stream)
        with pytest.raises(VoiceError):
            await anext(speak("第二段"))
        await stream.aclose()
        with pytest.raises(VoiceError):
            await anext(speak("不可复用"))
    assert not usage.complete and sockets[0].closed
    assert sockets[0].sent[-1]["type"] == "input_text_buffer.commit"


@pytest.mark.asyncio
async def test_upstream_privacy(adapter, caplog):
    service, sockets = adapter
    async with service.speaker(Usage()) as speak:
        sockets[0].push("error", error={"code": "private", "message": "private"})
        with pytest.raises(VoiceError) as error:
            await collect(speak("private"))
    assert "private" not in str(error.value) + caplog.text


def sse(model=EXPERT, receipt=True, done=True):
    events = [
        dict(choices=[dict(delta={"content": "首句"}, finish_reason=None)]),
        dict(choices=[dict(delta={}, finish_reason="stop")]),
    ]
    if receipt:
        events.append(dict(choices=[], usage={"prompt_tokens": 5, "completion_tokens": 2}))
    body = "".join(
        "data: " + json.dumps(dict(model=model, **e), ensure_ascii=False) + "\r\n\r\n"
        for e in events
    )
    return (body + ("data: [DONE]\n\n" if done else "")).encode()


async def mock_http(service, handler):
    await service._http.aclose()
    service._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


@pytest.mark.asyncio
async def test_pooled_stream(adapter):
    service, _ = adapter
    calls = []
    usage = Usage()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for b in sse():
                yield bytes([b])

    def handler(req):
        assert req.url.host == HOST and "cookie" not in req.headers
        payload = json.loads(req.content)
        assert payload["model"] == EXPERT and payload["enable_thinking"] is False
        assert payload["stream_options"]["include_usage"]
        calls.append(payload["max_tokens"])
        return httpx.Response(200, stream=Body(), headers={"set-cookie": "example=1; Path=/"})

    await mock_http(service, handler)
    for purpose, n in [("classifier", 4), ("expert", 240)]:
        assert await collect(service.generate([], purpose=purpose, max_tokens=n, usage=usage)) == [
            "首句"
        ]
    assert calls == [4, 240]
    assert usage == Usage(expert_in=5, expert_out=2, classifier_in=5, classifier_out=2)
    await service.aclose()
    assert service._http.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,data",
    ids=["redirect", "wrong", "cut", "invalid", "too_large"],
    argvalues=[
        (307, b""),
        (200, sse(model="wrong")),
        (200, sse(done=False)),
        (200, b"data: private\n"),
        (200, b"x" * (2**20 + 1)),
    ],
)
async def test_no_retry(adapter, status, data):
    service, _ = adapter
    calls = []
    usage = Usage()

    def handler(req):
        calls.append(req.url.host)
        return httpx.Response(status, content=data, headers={"location": "https://example.org/"})

    await mock_http(service, handler)
    with pytest.raises(VoiceError) as error:
        await collect(service.generate([], purpose="expert", max_tokens=240, usage=usage))
    assert calls == [HOST] and not usage.complete and "private" not in str(error.value)


@pytest.mark.asyncio
async def test_usage_missing_or_cancelled(adapter):
    service, _ = adapter
    replies = []

    def handler(req):
        response = httpx.Response(200, content=sse(receipt=False))
        replies.append(response)
        return response

    await mock_http(service, handler)
    for abort in (True, False):
        usage = Usage()
        stream = service.generate([], purpose="expert", max_tokens=240, usage=usage)
        assert await anext(stream) == "首句"
        if abort:
            await stream.aclose()
        else:
            assert await collect(stream) == []
        assert replies[-1].is_closed and not usage.complete
