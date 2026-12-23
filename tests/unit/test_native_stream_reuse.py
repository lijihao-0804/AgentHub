"""Exercise the real pooled HTTP/1.1 state machine over in-memory byte streams."""

import asyncio
import ssl
from collections import deque
from contextlib import aclosing

import httpcore
import httpx
import pytest
import pytest_asyncio

from packages.model_gateway.adapters.common.transport import close_provider_http_pools
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelUsage
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.models import ModelProfile, ProviderCredential

pytestmark = pytest.mark.asyncio

_BODY = (
    b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n'
    b"data: [DONE]\r\n\r\n"
)
_HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
_FIXED = (_HEAD + b"Content-Length: %d\r\n\r\n" % len(_BODY), _BODY)


def _chunk(data):
    return b"%x\r\n" % len(data) + data + b"\r\n"


_CHUNKED = (_HEAD + b"Transfer-Encoding: chunked\r\n\r\n", _chunk(_BODY))


class _Peer(httpcore.AsyncMockStream):
    def __init__(self, wire):
        super().__init__([])
        self.wire = wire
        self.parts = deque()
        self.closed = False

    def get_extra_info(self, info):
        if info == "server_addr":
            return "8.8.8.8", 443
        return super().get_extra_info(info)

    async def write(self, buffer, timeout=None):
        if buffer.startswith(b"POST "):
            self.wire.sends += 1
            self.parts.extend(self.wire.replies.popleft())

    async def read(self, max_bytes, timeout=None):
        part = self.parts.popleft()
        if part is None:
            self.wire.waiting.set()
            await asyncio.Future()
        if isinstance(part, Exception):
            raise part
        return part

    async def aclose(self):
        self.closed = True
        await super().aclose()


class _Wire:
    def __init__(self):
        self.replies = deque()
        self.peers = []
        self.sends = self.resolutions = 0
        self.waiting = asyncio.Event()
        self.policy = ProviderEgressPolicy(resolver=self.resolve)

    async def resolve(self, host, port):
        self.resolutions += 1
        return ["8.8.8.8"]

    async def connect(self, *args, **kwargs):
        peer = _Peer(self)
        self.peers.append(peer)
        return peer

    def stream(self):
        return NativeProviderAdapter(egress_policy=self.policy).stream(
            ModelProfile(model="demo", temperature=0, max_tokens=32, timeout_seconds=5),
            ProviderCredential(
                provider="openai-compatible",
                secret="synthetic",
                base_url="https://reuse.invalid/v1",
            ),
            ModelRequest(messages=(ModelMessage(role="user", content="ping"),)),
        )


@pytest_asyncio.fixture
async def wire(monkeypatch):
    wire = _Wire()
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", wire.connect)
    monkeypatch.setattr(
        httpx, "create_ssl_context", lambda **kw: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    )
    try:
        yield wire
    finally:
        async with asyncio.timeout(2):
            await close_provider_http_pools()


@pytest.mark.parametrize(
    "reply",
    [
        _FIXED,
        (*_CHUNKED, b"0\r\n", b"X-Last: yes\r\n\r\n"),
        (*_CHUNKED, _chunk(b"event: error\n\ndata: \xff\n\n"), b"0\r\n\r\n"),
    ],
    ids=["content-length", "chunked-trailers", "ignore-post-done-data"],
)
async def test_done_releases_reusable_connection_before_usage(wire, reply):
    wire.replies.extend([reply, _FIXED])
    async with aclosing(wire.stream()) as first:
        assert (await anext(first)).message_delta == "ok"
        assert (await anext(first)).usage == ModelUsage(3, 2, 5)
        second = [event async for event in wire.stream()]
        assert (await anext(first)).response == second[-1].response
    assert second[-1].response.content == "ok"
    assert wire.sends == wire.resolutions == 2
    assert len(wire.peers) == 1 and not wire.peers[0].closed


@pytest.mark.parametrize(
    "tail",
    [None, b"", b"bad chunk\r\n", httpcore.ReadTimeout(), httpcore.ReadError()],
    ids=["stall", "truncated", "invalid", "timeout", "disconnect"],
)
async def test_broken_tail_preserves_result_and_discards_connection(wire, tail):
    wire.replies.extend([(*_CHUNKED, tail), _FIXED])
    async with asyncio.timeout(1):
        events = [event async for event in wire.stream()]
    assert wire.sends == 1 and wire.peers[0].closed
    assert not wire.peers[0].parts
    assert events[-1].response.content == "ok"
    assert events[-1].response.usage == ModelUsage(3, 2, 5)
    assert len([event async for event in wire.stream()]) == 3
    assert len(wire.peers) == wire.sends == 2


@pytest.mark.parametrize("size", [1, 32 * 1024])
async def test_ready_tail_cannot_drain_unbounded_data(wire, size):
    block = _chunk(b"x" * size)
    tail = (block,) * 256 + (b"0\r\n\r\n",)
    wire.replies.append((*_CHUNKED, *tail))
    events = [event async for event in wire.stream()]
    assert events[-1].response.content == "ok"
    peer = wire.peers[0]
    assert peer.closed and wire.sends == 1
    assert 0 < len(tail) - len(peer.parts) <= (1 if size > 1 else 16)


@pytest.mark.parametrize("stall", [False, True])
@pytest.mark.parametrize("tail", [None, _chunk(b"x" * 32768)], ids=["stalled-read", "oversized"])
async def test_discard_failure_cannot_invalidate_done(wire, monkeypatch, stall, tail):
    wire.replies.extend([(*_CHUNKED, tail), _FIXED])
    async with aclosing(wire.stream()) as stream:
        assert (await anext(stream)).message_delta == "ok"
        peer = wire.peers[0]
        close = peer.aclose

        async def broken_close():
            await close()
            if stall:
                await asyncio.Future()
            raise httpcore.CloseError()

        monkeypatch.setattr(peer, "aclose", broken_close)
        async with asyncio.timeout(1):
            events = [event async for event in stream]
        assert events[-1].response.content == "ok"
        assert peer.closed and wire.sends == 1
    async with asyncio.timeout(1):
        following = [event async for event in wire.stream()]
    assert following[-1].response.content == "ok"
    assert len(wire.peers) == wire.sends == 2


@pytest.mark.parametrize("close_error", [False, True])
async def test_caller_cancellation_while_reading_http_terminator_propagates(
    wire, monkeypatch, close_error
):
    wire.replies.append((*_CHUNKED, None))
    async with aclosing(wire.stream()) as stream:
        assert (await anext(stream)).message_delta == "ok"
        task = asyncio.create_task(anext(stream))
        await asyncio.wait_for(wire.waiting.wait(), 1)
        if close_error:
            peer = wire.peers[0]
            close = peer.aclose

            async def fail_on_abort():
                await close()
                raise httpcore.CloseError()

            monkeypatch.setattr(peer, "aclose", fail_on_abort)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert wire.sends == 1 and wire.peers[0].closed


async def test_outer_deadline_is_not_a_best_effort_tail_timeout(wire):
    wire.replies.append((*_CHUNKED, None))
    async with aclosing(wire.stream()) as stream:
        assert (await anext(stream)).message_delta == "ok"
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0):
                await anext(stream)
    assert wire.waiting.is_set() and wire.peers[0].closed
    assert wire.sends == 1
