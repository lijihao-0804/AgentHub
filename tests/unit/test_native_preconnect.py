"""Exercise production HTTP/1.1 pooling with just DNS and the TLS peer simulated."""

import asyncio
import ssl
import time
from types import SimpleNamespace

import httpcore
import pytest
import pytest_asyncio
from httpcore._backends.mock import AsyncMockStream

from packages.model_gateway.adapters.common import transport
from packages.model_gateway.egress import ProviderEgressError, ProviderEgressPolicy

pytestmark = pytest.mark.asyncio
_ORIGIN = "https://api.deepseek.com"
_PUBLIC = "93.184.216.34"
_OTHER = "93.184.216.35"
_OK = b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\nSet-Cookie: test=one\r\n\r\n"


class Peer(AsyncMockStream):
    def __init__(self, ip, network):
        super().__init__([network.reply, _OK])
        self.ip = ip
        self.network = network
        self.sent = bytearray()
        self.closed = False

    async def write(self, buffer, timeout=None):
        self.sent.extend(buffer)

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert ssl_context.check_hostname
        self.network.tls.append(server_hostname)
        return self

    def get_extra_info(self, info):
        if info == "server_addr":
            return (self.ip, 443)
        return super().get_extra_info(info)

    async def read(self, max_bytes, timeout=None):
        if self.network.hang:
            self.network.started.set()
            await asyncio.Future()
        return await super().read(max_bytes, timeout)

    async def aclose(self):
        self.closed = True
        await super().aclose()


@pytest_asyncio.fixture
async def network(monkeypatch):
    state = SimpleNamespace(
        answers=[_PUBLIC],
        peer=None,
        reply=_OK,
        hang=False,
        started=asyncio.Event(),
        dns=[],
        connections=[],
        tls=[],
        evidence=[],
    )

    async def resolve(host, port, **kwargs):
        state.dns.append((host, port))
        return [(None, None, None, None, (ip, port)) for ip in state.answers]

    async def connect(self, host, port, **kwargs):
        stream = Peer(state.peer or host, state)
        state.connections.append((host, port, stream))
        return stream

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    record = transport.timing.record_connection

    def capture(reused):
        state.evidence.append(reused)
        record(reused)

    monkeypatch.setattr(transport.timing, "record_connection", capture)
    try:
        yield state
    finally:
        await transport.close_provider_http_pools()


async def _next_request(base_url=None):
    # Same entry point as NativeProviderAdapter, with a fresh default policy.
    # A HEAD suffices to prove socket reuse; no model, credentials or prompt.
    async with transport.guarded_http_client(
        "deepseek",
        base_url,
        2,
        policy=ProviderEgressPolicy(),
        streaming=True,
    ) as bound:
        response = await bound.client.head(bound.base_url + "/")
        assert response.status_code == 200


@pytest.mark.parametrize("base_url", [None, _ORIGIN, _ORIGIN + "/"])
async def test_once_minimal_head_and_real_pool_reuse(network, monkeypatch, base_url):
    marks = []
    monkeypatch.setattr(transport.timing, "mark_dispatch", lambda: marks.append("send"))
    monkeypatch.setattr(transport.timing, "mark", marks.append)
    monkeypatch.setattr(transport.timing, "observe", lambda name, ms: marks.append(name))
    results = await asyncio.gather(*(transport.preconnect_deepseek() for _ in range(4)))
    assert results.count(True) == 1
    assert not marks
    assert not network.evidence
    ((ip, port, stream),) = network.connections
    assert (ip, port) == (_PUBLIC, 443)
    assert stream.sent.lower() == b"head / http/1.1\r\nhost: api.deepseek.com\r\n\r\n"
    await _next_request(base_url)
    assert network.tls == ["api.deepseek.com"]
    assert network.dns == [("api.deepseek.com", 443)] * 2
    assert len(network.connections) == 1
    assert stream.sent.count(b"HEAD / HTTP/1.1") == 2
    assert b"cookie" not in stream.sent.lower()
    assert marks == ["send", "connection_wait_ms", "response_headers_ms"]
    assert network.evidence == [True]
    assert not await transport.preconnect_deepseek()
    await transport.close_provider_http_pools()
    assert stream.closed


@pytest.mark.parametrize(
    "status", [b"401 Unauthorized", b"404 Not Found", b"405 Method Not Allowed"]
)
async def test_index_not_required_for_warm_connection(network, status):
    network.reply = b"HTTP/1.1 " + status + b"\r\nContent-Length: 18\r\n\r\n"
    assert await transport.preconnect_deepseek()
    await _next_request()
    assert len(network.connections) == 1


async def test_no_probe_if_regular_request_already_used_scope(network):
    await _next_request()
    assert not await transport.preconnect_deepseek()
    assert network.dns == [("api.deepseek.com", 443)]
    assert network.connections[0][2].sent.count(b"HEAD ") == 1


@pytest.mark.parametrize(
    "reply",
    [
        b"HTTP/1.1 302 Found\r\nLocation: https://other.invalid/\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n",
        b"HTTP/1.1 503 Unavailable\r\nContent-Length: 0\r\n\r\n",
    ],
)
async def test_redirect_or_no_reusable_connection(network, reply):
    network.reply = reply
    assert not await transport.preconnect_deepseek()
    assert network.dns == [("api.deepseek.com", 443)]
    ((_, _, stream),) = network.connections
    assert stream.sent.count(b"HEAD ") == 1 and stream.closed
    network.reply = _OK
    await _next_request()
    assert len(network.connections) == 2


async def test_dns_mixed_and_peer_mismatch_block_before_send(network):
    network.answers = [_PUBLIC, "127.0.0.1"]
    assert not await transport.preconnect_deepseek()
    assert network.connections == []
    await transport.close_provider_http_pools()
    network.answers = [_PUBLIC]
    network.peer = _OTHER
    assert not await transport.preconnect_deepseek()
    ((_, _, stream),) = network.connections
    assert stream.closed and not stream.sent


async def test_warm_socket_reauthorizes_and_rotates(network):
    assert await transport.preconnect_deepseek()
    stream = network.connections[0][2]
    network.answers = ["10.0.0.1"]
    with pytest.raises(ProviderEgressError):
        await _next_request()
    assert not network.evidence
    assert stream.sent.count(b"HEAD ") == 1
    network.answers = [_OTHER]
    await _next_request()
    assert [ip for ip, _, _ in network.connections] == [_PUBLIC, _OTHER]
    assert stream.closed
    assert network.evidence == [False]


async def test_timeout_does_not_poison_later_request(network, monkeypatch):
    # Loading the system certificate bundle on Windows can exceed our
    # deliberately short timeout. Target the stalled response, not setup.
    context = transport.httpx.create_ssl_context(verify=True, trust_env=False)
    monkeypatch.setattr(transport.httpx, "create_ssl_context", lambda **kwargs: context)
    monkeypatch.setattr(transport, "_PRECONNECT_TIMEOUT", 0.25)
    network.hang = True
    async with asyncio.timeout(2):
        assert not await transport.preconnect_deepseek()
    assert network.started.is_set() and network.connections[0][2].closed
    network.hang = False
    await _next_request()
    assert len(network.connections) == 2


async def test_external_cancellation_propagates_and_releases(network):
    network.hang = True
    task = asyncio.create_task(transport.preconnect_deepseek())
    await asyncio.wait_for(network.started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert network.connections[0][2].closed
    assert not any(slot.busy for slot in transport._registry().slots)


async def test_scope_isolated_and_existing_connection_not_displaced(network, monkeypatch):
    monkeypatch.setattr(transport, "_MAX_CONNECTIONS", 1)
    await _next_request(_ORIGIN + "/v1")
    assert not await transport.preconnect_deepseek()
    await _next_request(_ORIGIN + "/v1")
    assert len(network.connections) == 1
    assert network.connections[0][2].sent.count(b"HEAD /v1/ HTTP/1.1") == 2
    assert not network.evidence


async def test_cold_then_same_http11_connection_produces_distinct_evidence(network):
    attempt = transport.timing.GatewayTiming(None, time.perf_counter(), operation="stream")
    with attempt.bind():
        attempt.begin("native")
        await _next_request()
        assert attempt.connection_reused is False
        attempt.begin("native")
        assert attempt.connection_reused is None
        await _next_request()
        assert attempt.connection_reused is True
    assert network.evidence == [False, True]
    assert len(network.connections) == 1


async def test_no_tcp_evidence_if_peer_never_authorized(network):
    network.peer = _OTHER
    with pytest.raises(ProviderEgressError):
        await _next_request()
    assert not network.evidence


async def test_httpcore_reconnect_after_checkout_is_not_reuse(network, monkeypatch):
    assert await transport.preconnect_deepseek()
    original = httpcore.AsyncConnectionPool.handle_async_request

    async def disconnect(pool, request):
        # Lose the original connection after the transport's idle snapshot.
        await pool.connections[0].aclose()
        return await original(pool, request)

    monkeypatch.setattr(httpcore.AsyncConnectionPool, "handle_async_request", disconnect)
    await _next_request()
    assert len(network.connections) == 2
    assert network.evidence == [False]


async def test_absent_tcp_trace_does_not_mean_reuse(network, monkeypatch):
    original = httpcore.AsyncConnectionPool.handle_async_request

    async def suppress_tcp_trace(pool, request):
        trace = request.extensions["trace"]

        async def filtered(name, info):
            if not name.startswith("connection.connect_tcp"):
                await trace(name, info)

        request.extensions["trace"] = filtered
        return await original(pool, request)

    monkeypatch.setattr(httpcore.AsyncConnectionPool, "handle_async_request", suppress_tcp_trace)
    await _next_request()
    assert network.evidence == []


async def test_renew_only_on_demand_after_cooldown_and_expiry(network):
    registry = transport._registry()
    started = asyncio.get_running_loop().time()
    assert await transport.preconnect_deepseek()
    assert registry.deepseek_preconnect_after >= started + 20
    # Moving the registry deadline avoids changing asyncio's clock or sleeping.
    registry.deepseek_preconnect_after = 0
    assert not await transport.preconnect_deepseek()
    first = registry.slots[0]
    first.idle_until = 0
    assert await transport.preconnect_deepseek()
    assert network.connections[0][2].closed
    assert len(network.connections) == 2
    registry.slots[0].idle_until = 0
    assert not await transport.preconnect_deepseek()
    assert len(network.dns) == 2
    assert network.evidence == []


async def test_eviction_never_triggers_a_probe_until_requested(network):
    registry = transport._registry()
    assert await transport.preconnect_deepseek()
    slot = registry.slots[0]
    slot.cancel_timer()
    registry.expire(slot)
    await asyncio.gather(*registry.closing)
    assert registry.slots == [] and network.connections[0][2].closed
    assert not await transport.preconnect_deepseek()
    registry.deepseek_preconnect_after = 0
    await asyncio.sleep(0)
    assert len(network.connections) == 1
    assert await transport.preconnect_deepseek()
    assert len(network.connections) == 2


async def test_failed_probe_throttled_then_real_request_not_delayed(network):
    network.answers = ["127.0.0.1"]
    assert not await transport.preconnect_deepseek()
    network.answers = [_PUBLIC]
    assert not await transport.preconnect_deepseek()
    assert len(network.dns) == 1
    await _next_request()
    assert network.evidence == [False]


async def test_busy_probe_does_not_block_regular_request(network, monkeypatch):
    monkeypatch.setattr(transport, "_MAX_PER_SCOPE", 2)
    monkeypatch.setattr(transport, "_MAX_CONNECTIONS", 2)
    network.hang = True
    task = asyncio.create_task(transport.preconnect_deepseek())
    try:
        await asyncio.wait_for(network.started.wait(), 2)
        network.hang = False
        await _next_request()
        assert not task.done()
        assert len(network.connections) == 2
        assert network.evidence == [False]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_busy_regular_request_skips_probe(network):
    network.hang = True
    task = asyncio.create_task(_next_request())
    try:
        await asyncio.wait_for(network.started.wait(), 2)
        assert not await transport.preconnect_deepseek()
        assert len(network.connections) == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
