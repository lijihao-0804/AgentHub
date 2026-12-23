"""Exercise real HTTPX/httpcore parsing and scheduling over in-memory sockets."""

import asyncio
import ssl
import time
from decimal import Decimal

import httpcore
import httpx
import pytest
import pytest_asyncio

from packages.model_gateway.adapters.common import transport as tr
from packages.model_gateway.adapters.openai_compatible import adapter as native
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.contracts import ModelCapabilities, ModelMessage, ModelRequest
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.timing import GatewayTiming
from tests.unit.test_provider_http_egress import _profile

_URL = "https://model.invalid/v1"
_HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n"


class _Wire(httpcore.AsyncMockStream):
    def __init__(self):
        super().__init__([])
        self.parts = []
        self.read_limits = []
        self.sends = self.connections = self.resolutions = 0
        self.waiting = asyncio.Event()
        self.stall = ""
        self.delay = 0
        self.policy = ProviderEgressPolicy(resolver=self.resolve)

    async def resolve(self, host, port):
        self.resolutions += 1
        if self.stall == "dns":
            await asyncio.sleep(1)
        if self.stall == "combined":
            await asyncio.sleep(0.1)
        return ["8.8.8.8"]

    async def connect(self, *args, **kwargs):
        self.connections += 1
        return self

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        if self.stall == "tls":
            await asyncio.sleep(1)
        if self.stall == "combined":
            await asyncio.sleep(0.1)
        return self

    def get_extra_info(self, info):
        if info == "server_addr":
            return "8.8.8.8", 443
        return super().get_extra_info(info)

    async def read(self, max_bytes, timeout=None):
        self.read_limits.append(timeout)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.parts:
            return self.parts.pop(0)
        self.waiting.set()
        await asyncio.sleep(1)
        raise AssertionError("missing deadline")

    async def write(self, buffer, timeout=None):
        if buffer.startswith(b"POST "):
            self.sends += 1

    def client(self, seconds=300):
        return tr.guarded_http_client("openai", _URL, seconds, policy=self.policy)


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
        await tr.close_provider_http_pools()


@pytest.mark.asyncio
async def test_phase_caps_and_warm_connection_timing(wire):
    wire.parts = [_HEAD, b"ok"] * 2
    for _ in range(2):
        timing = GatewayTiming(None, time.perf_counter())
        with timing.bind():
            async with wire.client() as bound:
                assert (await bound.client.post(_URL)).content == b"ok"
        assert 0 <= timing.values["connection_wait_ms"] <= timing.values["response_headers_ms"]
        assert "first_content_ms" not in timing.values
    assert wire.sends == wire.resolutions == 2
    assert wire.connections == 1
    assert wire.read_limits == [tr._HEADERS_SECONDS, tr._READ_IDLE_SECONDS] * 2
    assert min(wire.read_limits) > 42
    assert set(tr._phase_timeouts(0.01).as_dict().values()) == {0.01}


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["dns", "tls", "combined"])
async def test_connect_deadline_before_write_has_no_timing(wire, monkeypatch, stage):
    monkeypatch.setattr(tr, "_CONNECT_SECONDS", 0.16 if stage == "combined" else 0.04)
    wire.stall = stage
    wire.parts = [_HEAD, b"ok"]
    timing = GatewayTiming(None, time.perf_counter())
    with timing.bind():
        async with wire.client() as bound:
            with pytest.raises(httpcore.ConnectTimeout):
                await bound.client.post(_URL, timeout=500)
    assert not timing.values and wire.sends == 0
    assert all(not slot.busy for slot in tr._registry().slots)


@pytest.mark.asyncio
async def test_pool_timeout_precedes_dns(wire, monkeypatch):
    monkeypatch.setattr(tr, "_MAX_PER_SCOPE", 1)
    monkeypatch.setattr(tr, "_POOL_WAIT_SECONDS", 0.04)
    wire.parts = [_HEAD, b"ok"]
    async with wire.client() as a, wire.client() as b:
        async with a.client.stream("POST", _URL) as response:
            with pytest.raises(httpcore.PoolTimeout):
                await b.client.post(_URL)
            assert await response.aread() == b"ok"
    assert wire.resolutions == wire.sends == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_native_watchdog_does_not_request_replay(wire, monkeypatch, body, stream):
    monkeypatch.setattr(tr, "_READ_IDLE_SECONDS" if body else "_HEADERS_SECONDS", 0.05)
    wire.parts = [_HEAD, b"x"] if body else [b"HTTP/1.1 200 OK\r\n", b"X: pending"]
    adapter = NativeProviderAdapter(egress_policy=wire.policy)
    profile, credential = _profile("openai", base_url=_URL, model="test")
    request = ModelRequest(messages=(ModelMessage(role="user", content="test"),))
    timing = GatewayTiming(None, time.perf_counter())
    with timing.bind(), pytest.raises(ModelGatewayError) as caught:
        if stream:
            await anext(adapter.stream(profile, credential, request))
        else:
            await adapter.complete(profile, credential, request)
    assert caught.value.code == ModelGatewayErrorCode.MODEL_TIMEOUT
    assert not caught.value.retryable
    assert wire.sends == 1 and wire.waiting.is_set()
    assert "connection_wait_ms" in timing.values
    assert ("response_headers_ms" in timing.values) is body
    assert all(not slot.busy for slot in tr._registry().slots)


@pytest.mark.asyncio
async def test_idle_is_not_consumer_time_or_total(wire, monkeypatch):
    monkeypatch.setattr(tr, "_READ_IDLE_SECONDS", 0.03)
    monkeypatch.setattr(tr, "_HEADERS_SECONDS", 0.06)
    wire.parts = [_HEAD, b"a", b"b"]
    async with wire.client() as bound:
        async with bound.client.stream("POST", _URL) as response:
            chunks = response.aiter_bytes()
            assert await anext(chunks) == b"a"
            await asyncio.sleep(0.08)
            assert await anext(chunks) == b"b"
            assert await anext(chunks, None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [False, True])
async def test_cancel_releases_lease_without_resending(wire, body):
    wire.parts = [_HEAD] if body else []
    async with wire.client() as bound:
        task = asyncio.create_task(bound.client.post(_URL))
        await asyncio.wait_for(wire.waiting.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not bound.transport.active
        assert all(not slot.busy for slot in tr._registry().slots)
        assert wire.sends == 1


@pytest.mark.asyncio
async def test_short_profile_includes_pre_send_time_and_sdk_cannot_extend_it(wire):
    async with wire.client(0.02) as bound:
        await asyncio.sleep(0.05)
        with pytest.raises(httpcore.ConnectTimeout):
            await bound.client.post(_URL, timeout=300)
    assert wire.sends == wire.resolutions == 0


@pytest.mark.asyncio
async def test_fragmented_headers_do_not_restart_deadline(wire, monkeypatch):
    monkeypatch.setattr(tr, "_HEADERS_SECONDS", 0.12)
    wire.delay = 0.02
    wire.parts = [bytes([byte]) for byte in _HEAD] + [b"ok"]
    async with wire.client() as bound:
        with pytest.raises(tr.ProviderResponseTimeout):
            await bound.client.post(_URL)
    assert wire.parts and wire.sends == 1


@pytest.mark.asyncio
async def test_response_header_budget_does_not_cap_body_idle(wire, monkeypatch):
    monkeypatch.setattr(tr, "_HEADERS_SECONDS", 0.1)
    wire.parts = [_HEAD, b"ok"]
    async with wire.client() as bound:
        async with bound.client.stream("POST", _URL) as response:
            wire.delay = 0.15
            assert await response.aread() == b"ok"
    assert wire.read_limits == [0.1, tr._READ_IDLE_SECONDS]


@pytest.mark.asyncio
async def test_active_body_outlives_idle_but_not_outer_deadline(wire, monkeypatch):
    monkeypatch.setattr(tr, "_READ_IDLE_SECONDS", 0.1)
    wire.delay = 0.02
    wire.parts = [b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n"] + [b"x"] * 50
    async with wire.client() as bound:
        async with bound.client.stream("POST", _URL) as response:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.2):
                    await response.aread()
            assert 1 < len(wire.read_limits) < 51
    assert wire.sends == 1
    assert all(not slot.busy for slot in tr._registry().slots)


def _auto_attempt(wire, *, stream, seconds=90, caps=None):
    profile, credential = _profile(
        "deepseek", base_url="https://api.deepseek.com/v1", model="deepseek-flash"
    )
    profile.timeout_seconds = Decimal(seconds)
    profile.capabilities = (
        caps
        if caps is not None
        else {
            "gateway_adapter": "native",
            "reasoning_mode": "auto",
            "reasoning_modes": ["off", "low", "high"],
        }
    )
    request = ModelRequest(messages=(ModelMessage(role="user", content="test"),))
    adapter = NativeProviderAdapter(egress_policy=wire.policy)
    return adapter._attempt(profile, credential, request, stream=stream)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_auto_limits_are_profile_local_even_on_one_socket(wire, stream):
    frozen = ModelCapabilities(
        gateway_adapter="native", reasoning_mode="auto", reasoning_modes=("off", "low", "high")
    )
    for seconds, caps, expected in [
        (90, None, [30, 30]),
        (90, frozen, [30, 30]),
        (8, frozen, [8, 8]),
        (300, {"gateway_adapter": "native", "reasoning_mode": "default"}, [180, 120]),
        (90, {"reasoning_mode": "auto"}, [90, 90]),
        (90, {"gateway_adapter": "litellm", "reasoning_mode": "auto"}, [90, 90]),
        (42, {}, [42, 42]),
    ]:
        wire.parts = [_HEAD, b"ok"]
        async with _auto_attempt(wire, stream=stream, seconds=seconds, caps=caps) as response:
            assert await response.aread() == b"ok"
        assert wire.read_limits[-2:] == expected
    assert wire.sends == wire.resolutions == 7
    assert wire.connections == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [False, True])
async def test_auto_deadlines_interrupt_real_wait_without_replay(wire, monkeypatch, body):
    monkeypatch.setattr(native, "_AUTO_RESPONSE_PHASE_SECONDS", 0.08)
    wire.parts = [_HEAD] if body else []
    with pytest.raises(ModelGatewayError) as caught:
        async with _auto_attempt(wire, stream=True) as response:
            await response.aread()
    assert caught.value.code == ModelGatewayErrorCode.MODEL_TIMEOUT
    assert not caught.value.retryable and wire.sends == 1
    assert wire.waiting.is_set() and all(not slot.busy for slot in tr._registry().slots)


@pytest.mark.asyncio
async def test_auto_progress_can_exceed_phase_cap(wire, monkeypatch):
    monkeypatch.setattr(native, "_AUTO_RESPONSE_PHASE_SECONDS", 0.15)
    wire.parts = [b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n"] + [b"x"] * 6
    async with _auto_attempt(wire, stream=True) as response:
        wire.delay = 0.04
        assert await response.aread() == b"xxxxxx"
    assert wire.sends == 1


@pytest.mark.asyncio
async def test_auto_progress_cannot_extend_outer_total(wire, monkeypatch):
    monkeypatch.setattr(native, "_AUTO_RESPONSE_PHASE_SECONDS", 0.12)
    wire.parts = [b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n"] + [b"x"] * 40
    wire.delay = 0.02

    async def chunks():
        async with _auto_attempt(wire, stream=True) as response:
            async for block in response.aiter_bytes():
                yield block

    timing = GatewayTiming(None, time.perf_counter())
    received = []
    with pytest.raises(TimeoutError):
        async for block in timing.stream(chunks(), timeout=0.36):
            received.append(block)
    assert 0 < len(received) < 40
    assert wire.sends == 1 and all(not slot.busy for slot in tr._registry().slots)
