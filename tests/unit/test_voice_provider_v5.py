"""Offline HTTP/1.1 pool checks. Never resolve the provider hostname."""

import asyncio
import ssl
import threading

import httpx
import pytest
import pytest_asyncio

from packages.voice.contracts import Usage, VoiceError
from packages.voice.provider import AliyunVoiceProvider
from tests.unit.test_voice_provider import HOST, sse


@pytest_asyncio.fixture
async def wire(monkeypatch):
    calls = []
    writers = []
    finish = asyncio.Event()
    finish.set()

    async def serve(reader, writer):
        writers.append(writer)
        number = len(writers)
        try:
            while True:
                raw = await reader.readuntil(b"\r\n\r\n")
                line, *headers = raw.decode("ascii").strip().split("\r\n")
                fields = httpx.Headers([h.split(": ", 1) for h in headers])
                body = await reader.readexactly(int(fields.get("content-length", "0")))
                calls.append((number, line, fields))
                if b"disconnect-after-post" in body:
                    return
                writer.write(b"HTTP/1.1 200 OK\r\nSet-Cookie: id=turn; Path=/\r\n")
                if line.startswith("HEAD "):
                    writer.write(b"Content-Length: 0\r\n\r\n")
                else:
                    body = sse()
                    writer.write(b"Transfer-Encoding: chunked\r\n\r\n")
                    writer.write(b"%x\r\n%s\r\n" % (len(body), body))
                    await finish.wait()
                    writer.write(b"0\r\n\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    send = httpx.AsyncHTTPTransport.handle_async_request

    async def loopback(self, request):
        assert request.url.scheme == "https" and request.url.host == HOST
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=port)
        return await send(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", loopback)
    async with server:
        provider = AliyunVoiceProvider(HOST, "synthetic")
        try:
            yield provider, calls, finish
        finally:
            finish.set()
            await provider.aclose()
            for writer in writers:
                writer.close()
                await writer.wait_closed()


async def turn(provider):
    usage = Usage()
    stream = provider.generate([], purpose="expert", max_tokens=80, usage=usage)
    assert [text async for text in stream] == ["首句"]
    assert usage == Usage(expert_in=5, expert_out=2)


@pytest.mark.asyncio
async def test_chunked_done_reuses_one_connection(wire):
    provider, calls, _ = wire
    assert not calls
    for _ in range(3):
        await turn(provider)
    assert [n for n, _, _ in calls] == [1, 1, 1]
    assert all("cookie" not in headers for _, _, headers in calls)
    assert not provider._http.cookies


@pytest.mark.asyncio
async def test_anonymous_warmup_and_two_turns_one_socket(wire, monkeypatch):
    provider, calls, _ = wire
    contexts = []
    create = httpx.create_ssl_context

    def checked(**kwargs):
        assert kwargs == {"trust_env": False}
        context = create(**kwargs)
        contexts.append((threading.get_ident(), context))
        return context

    monkeypatch.setattr(httpx, "create_ssl_context", checked)
    results = await asyncio.gather(*(provider.prewarm() for _ in range(8)))
    assert results.count(True) == 1
    assert len(calls) == 1
    number, line, headers = calls[0]
    assert number == 1 and line == "HEAD / HTTP/1.1"
    assert dict(headers) == {"host": HOST}
    assert not provider._http.cookies
    await turn(provider)
    await turn(provider)
    assert [n for n, _, _ in calls] == [1, 1, 1]
    for _, line, headers in calls[1:]:
        assert line == "POST /compatible-mode/v1/chat/completions HTTP/1.1"
        assert headers["authorization"] == "Bearer synthetic" and "cookie" not in headers
    assert len(contexts) == 1
    thread, tls = contexts[0]
    assert thread != threading.get_ident()
    assert tls.verify_mode == ssl.CERT_REQUIRED and tls.check_hostname
    await provider.aclose()
    assert not await provider.prewarm()
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_authorized_pair_primes_two_independent_slots_without_credentials(wire):
    provider, calls, _ = wire
    assert await provider.prewarm(paired=True)
    assert len(calls) == 2 and {r[0] for r in calls} == {1, 2}
    assert all(
        line.startswith("HEAD ") and dict(headers) == {"host": HOST} for _, line, headers in calls
    )
    await asyncio.gather(turn(provider), turn(provider))
    assert {r[0] for r in calls[2:]} == {1, 2}
    assert len(calls) == 4 and not provider._http.cookies


@pytest.mark.asyncio
async def test_disconnect_after_post_on_warm_connection_is_not_replayed(wire):
    provider, calls, _ = wire
    assert await provider.prewarm()
    usage = Usage()
    stream = provider.generate(
        [{"role": "user", "content": "disconnect-after-post"}],
        purpose="expert",
        max_tokens=80,
        usage=usage,
    )
    with pytest.raises(VoiceError, match="voice_generate"):
        await anext(stream)
    assert not usage.complete
    assert [(number, line.split()[0]) for number, line, _ in calls] == [(1, "HEAD"), (1, "POST")]


@pytest.mark.asyncio
async def test_missing_http_end_does_not_block_or_reissue(wire):
    provider, calls, finish = wire
    finish.clear()
    async with asyncio.timeout(2):
        await turn(provider)
    assert len(calls) == 1
    finish.set()
    await turn(provider)
    assert [n for n, _, _ in calls] == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["redirect", "connect", "cancel"])
async def test_no_retry_or_redirect(monkeypatch, failure):
    requests = []

    async def fail(self, request):
        requests.append(request)
        if failure == "redirect":
            return httpx.Response(307, headers={"location": "https://invalid.invalid/"})
        if failure == "cancel":
            raise asyncio.CancelledError
        raise httpx.ConnectError("synthetic")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail)
    provider = AliyunVoiceProvider(HOST, "synthetic")
    try:
        if failure == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await provider.prewarm()
        else:
            assert not await provider.prewarm()
        assert len(requests) == 1 and "authorization" not in requests[0].headers
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else VoiceError):
            await turn(provider)
        assert [request.method for request in requests] == ["HEAD", "POST"]
    finally:
        await provider.aclose()
