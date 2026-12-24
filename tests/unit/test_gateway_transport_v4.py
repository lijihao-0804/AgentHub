"""Coach and native HTTP/1.1 leases with in-memory DNS and TLS peers only."""

import asyncio
import ssl
import threading
from contextvars import ContextVar

import pytest

from apps.api.coach_connections import CoachConnections
from packages.model_gateway.adapters.common import transport
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.models import ModelProfile, ProviderCredential
from tests.unit import test_native_preconnect as preconnect
from tests.unit.test_native_preconnect import Peer, _next_request
from tests.unit.test_native_stream_reuse import _FIXED

pytestmark = pytest.mark.asyncio
network = preconnect.network


async def test_cancelled_probe_cannot_hide_a_live_model_socket(network):
    network.hang = True
    coach = CoachConnections()
    try:
        coach.prepare()
        await asyncio.wait_for(network.started.wait(), 2)
        network.hang = False
        await _next_request()
    finally:
        await coach.close()
    assert network.connections[0][2].closed
    await _next_request()
    assert len(network.dns) == 3
    assert len(network.connections) == 2
    assert network.evidence == [False, True]


async def test_cold_trust_load_runs_off_loop_without_request_context(network, monkeypatch):
    caller = threading.get_ident()
    marker = ContextVar("synthetic_request", default=None)
    loads = []

    def load(*, verify, trust_env):
        loads.append((threading.get_ident() == caller, marker.get(), verify, trust_env))
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    monkeypatch.setattr(transport.httpx, "create_ssl_context", load)
    token = marker.set("private")
    try:
        await _next_request()
        await _next_request()
    finally:
        marker.reset(token)
    assert loads == [(False, None, True, False)]
    assert network.evidence == [False, True]


async def test_cancel_during_trust_load_cannot_dispatch_later(network, monkeypatch):
    loop = asyncio.get_running_loop()
    started, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()

    def load(**kwargs):
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(3)
            return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(transport.httpx, "create_ssl_context", load)
    request = asyncio.create_task(_next_request())
    try:
        await asyncio.wait_for(started.wait(), 2)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
    await asyncio.wait_for(finished.wait(), 2)
    assert not network.connections and not transport._registry().slots


async def test_coach_probe_and_native_stream_share_only_socket(network, monkeypatch):
    read = Peer.read
    replies = iter(_FIXED * 2)

    async def respond(peer, max_bytes, timeout=None):
        if b"POST " in peer.sent:
            return next(replies)
        return await read(peer, max_bytes, timeout)

    monkeypatch.setattr(Peer, "read", respond)
    coach = CoachConnections()
    try:
        coach.prepare()
        assert await coach._task
        for key in ("synthetic-a", "synthetic-b"):
            adapter = NativeProviderAdapter(egress_policy=ProviderEgressPolicy())
            events = [
                event
                async for event in adapter.stream(
                    ModelProfile(model="demo", temperature=0, max_tokens=32, timeout_seconds=5),
                    ProviderCredential(provider="deepseek", secret=key, base_url=None),
                    ModelRequest(messages=(ModelMessage(role="user", content="ping"),)),
                )
            ]
            assert events[-1].response.content == "ok"
        assert network.evidence == [True, True]
        assert len(network.dns) == 3
        ((_, _, peer),) = network.connections
        probe, first, second = bytes(peer.sent).lower().split(b"post ")
        assert probe == b"head / http/1.1\r\nhost: api.deepseek.com\r\n\r\n"
        assert b"cookie:" not in first + second
        for request, key in ((first, b"synthetic-a"), (second, b"synthetic-b")):
            assert request.count(b"authorization:") == 1
            assert b"authorization: bearer " + key + b"\r\n" in request
    finally:
        await coach.close()
