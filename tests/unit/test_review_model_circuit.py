"""Offline physical-send checks for the process-shared model breaker."""

import asyncio
import logging
from uuid import UUID, uuid4

import pytest

from packages.model_gateway.adapters.litellm import LiteLLMProviderAdapter
from packages.model_gateway.circuit_breaker import ModelCircuitBreaker
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from tests.unit.test_model_gateway_service import FakeRepository, request, setup_chain

A = "https://models.invalid/tenant-a"
B = "https://models.invalid/tenant-b"
SECRET = "synthetic-g1-not-for-logs"


class Client:
    def __init__(self):
        self.calls = []
        self.error = None
        self.started = asyncio.Event()
        self.block = None

    async def acompletion(self, **kwargs):
        self.calls.append(kwargs["api_base"])
        self.started.set()
        if self.block:
            await self.block.wait()
        if self.error:
            exc = RuntimeError(SECRET)
            exc.status_code = self.error
            raise exc
        return {"choices": [{"message": {"content": "sent"}, "finish_reason": "stop"}]}


def _gateway(breaker, client, endpoint, *, workspace=None, credential_id=None):
    ctx, (profile, _), cred = setup_chain()
    if workspace:
        ctx = workspace
        profile.workspace_id = cred.workspace_id = UUID(ctx.workspace_id)
    if credential_id:
        profile.provider_credential_id = cred.id = credential_id
    cred.secret = SECRET + str(cred.id)
    cred.base_url = endpoint
    profile.fallback_profile_id = None
    gateway = ModelGatewayService(
        FakeRepository([profile], [cred]), LiteLLMProviderAdapter(client), circuit_breaker=breaker
    )
    return gateway, ctx, profile.id, cred


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "stream", "health"])
async def test_429_scopes_and_single_half_open_send(operation, caplog):
    now = [0.0]
    breaker = ModelCircuitBreaker(clock=lambda: now[0])
    client = Client()
    a, ctx, pid, cred = _gateway(breaker, client, A)
    client.error = 429
    caplog.set_level(logging.INFO)
    for _ in range(3):
        if operation == "health":
            assert (await a.health(ctx, pid)).status.value == "degraded"
        else:
            with pytest.raises(ModelGatewayError) as caught:
                if operation == "stream":
                    _ = [event async for event in a.stream(ctx, pid, request())]
                else:
                    await a.generate(ctx, pid, request())
            assert caught.value.code == ModelGatewayErrorCode.MODEL_RATE_LIMITED
            assert SECRET not in str(caught.value)
    assert len(client.calls) == 3
    assert SECRET not in repr(breaker._states) + caplog.text
    assert A not in repr(breaker._states)
    client.error = None
    # A new gateway for each control, including the same credential ID in a
    # different tenant and the same tenant/credential with a changed route.
    for endpoint, workspace, credential_id in [
        (B, None, None),
        (A, None, cred.id),
        (A, ctx, None),
        (B, ctx, cred.id),
    ]:
        b, other, other_pid, _ = _gateway(
            breaker, client, endpoint, workspace=workspace, credential_id=credential_id
        )
        assert (await b.generate(other, other_pid, request())).content == "sent"
    assert len(client.calls) == 7
    cred.secret = SECRET + "-rotated"
    assert (await a.health(ctx, pid)).status.value == "unavailable"
    with pytest.raises(ModelGatewayError):
        await a.generate(ctx, pid, request())
    with pytest.raises(ModelGatewayError):
        _ = [event async for event in a.stream(ctx, pid, request())]
    assert len(client.calls) == 7

    now[0] = 30
    client.started.clear()
    client.block = asyncio.Event()
    probe = asyncio.create_task(a.generate(ctx, pid, request()))
    try:
        async with asyncio.timeout(3):
            await client.started.wait()
            with pytest.raises(ModelGatewayError):
                await a.generate(ctx, pid, request())
            assert len(client.calls) == 8
    finally:
        client.block.set()
        await probe
    assert (await a.generate(ctx, pid, request())).content == "sent"
    assert len(client.calls) == 9
    assert not breaker._states


@pytest.mark.asyncio
async def test_outage_shared_only_on_same_normalized_route():
    breaker = ModelCircuitBreaker(failure_threshold=1)
    client = Client()
    a, ctx, pid, _ = _gateway(breaker, client, A)
    client.error = 503
    with pytest.raises(ModelGatewayError) as caught:
        await a.generate(ctx, pid, request())
    assert caught.value.code == ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE
    client.error = None
    b, other, other_pid, _ = _gateway(breaker, client, "https://MODELS.invalid:443/tenant-a")
    with pytest.raises(ModelGatewayError):
        await b.generate(other, other_pid, request())
    assert len(client.calls) == 1
    c, third, third_pid, _ = _gateway(breaker, client, B)
    assert (await c.generate(third, third_pid, request())).content == "sent"
    assert len(client.calls) == 2


def test_bounded_failure_state_keeps_inflight_probe():
    breaker = ModelCircuitBreaker(failure_threshold=1, recovery_timeout_seconds=0, max_states=3)

    def attempt(credential_id):
        return breaker.acquire_attempt(
            "provider", "model", base_url=A, workspace_id="a", credential_id=credential_id
        )

    first = uuid4()
    attempt(first).failure(ModelGatewayErrorCode.MODEL_RATE_LIMITED)
    probe = attempt(first)
    for _ in range(50):
        attempt(uuid4()).failure(ModelGatewayErrorCode.MODEL_RATE_LIMITED)
        assert len(breaker._states) <= 3
    assert attempt(first) is None
    probe.success()
    assert attempt(first) is not None
    assert attempt(first) is not None


def test_late_failure_cannot_replace_retained_state_after_eviction():
    breaker = ModelCircuitBreaker(failure_threshold=2, max_states=1)
    stale = breaker.acquire("provider", "old")
    breaker.record_failure(*breaker.acquire("provider", "old"))
    breaker.record_failure(*breaker.acquire("provider", "current"))
    breaker.record_failure(*stale)
    breaker.record_failure(*breaker.acquire("provider", "current"))
    assert not breaker.allow("provider", "current")
    assert breaker.allow("provider", "old")
