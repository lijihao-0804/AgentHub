"""Offline final authorization boundary with a shared synthetic ledger."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts import ctx43_gateway as gateway


@pytest.fixture
def world(monkeypatch):
    events = []

    class Ledger:
        def reserve(self, key, **kwargs):
            events.append("reserve")
            if key == "fault":
                raise PermissionError("storage unavailable")

        def settle(self, key, **kwargs):
            events.append("settle")

        def stop_short(self, reason, gateway_code):
            assert reason is gateway.ShortStop.RESERVATION
            assert gateway_code is None
            events.append("stop")

        async def stream(self, *args):
            events.append("stream")
            usage = SimpleNamespace(input_tokens=12, output_tokens=2, cached_tokens=0)
            response = SimpleNamespace(
                content="ok", finish_reason="stop", tool_calls=(), usage=usage
            )
            yield SimpleNamespace(message_delta="ok", response=response)

    ledger = Ledger()

    def build(*args, **kwargs):
        events.append("build")
        return ledger, "fake"

    monkeypatch.setattr(gateway, "build_gateway", build)
    monkeypatch.setattr(gateway, "admit", lambda rows, **kw: (rows, {"estimated": 12}))

    def transport():
        obj = object.__new__(gateway.ContextTransport)
        obj._ledger = ledger
        obj._workspace = str(uuid4())
        obj._base = "https://example.invalid"
        obj._key = "synthetic"
        obj._adapter = None
        obj._short_context = True
        return obj

    return events, transport(), transport()


async def send(client, key="sample", **kwargs):
    return await client.request(
        key, [{"role": "user", "content": "sample"}], window=4096, reserve=128, **kwargs
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [True, False])
async def test_final_gate_after_build_before_reservation(world, strict):
    events, client, peer = world

    def gate():
        events.append("authorize")
        return True

    await send(client, strict_decision=strict, authorize=gate)
    assert events == ["build", "authorize", "reserve", "stream", "settle"]


async def asynchronous():
    return True


def unavailable():
    raise RuntimeError("private detail")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gate", [lambda: False, lambda: None, lambda: 1, asynchronous, unavailable, 0]
)
async def test_denial_has_no_side_effect_or_fallback(world, gate):
    events, client, peer = world
    with pytest.raises(PermissionError, match="^context authorization denied$"):
        await send(client, authorize=gate)
    assert events == ["build"]
    await send(client, authorize=lambda: True)
    await send(peer, "legacy")
    assert events[1:] == ["build", "reserve", "stream", "settle"] * 2


@pytest.mark.asyncio
async def test_revoked_during_preparation(world):
    events, client, _ = world
    assert not events
    with pytest.raises(PermissionError):
        await send(client, authorize=lambda: "build" not in events)
    assert events == ["build"]


@pytest.mark.asyncio
async def test_permission_error_inside_reserve_still_blocks_shared_ledger(world):
    events, client, peer = world
    with pytest.raises(gateway.MeteringFailure):
        await send(client, "fault", authorize=lambda: True)
    with pytest.raises(gateway.MeteringFailure, match="blocked"):
        await send(peer)
    assert events == ["build", "reserve", "stop"]
