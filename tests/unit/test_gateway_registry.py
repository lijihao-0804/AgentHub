"""Adapter selection is server-controlled. Cancellation releases the same attempt."""

import asyncio
import sys
import time
from contextlib import aclosing
from types import SimpleNamespace

import pytest

from packages.model_gateway.registry import ProviderRegistry, warm_coach_sdk
from packages.model_gateway.timing import GatewayTiming, mark, observe


def test_native_start_with_no_sdk_and_no_implicit_recovery(monkeypatch):
    monkeypatch.setitem(sys.modules, "litellm", None)
    monkeypatch.setitem(sys.modules, "openai", None)
    monkeypatch.delenv("AGENTHUB_MODEL_ADAPTER", raising=False)
    warm_coach_sdk()
    registry = ProviderRegistry()
    profile = SimpleNamespace(capabilities=SimpleNamespace())
    assert registry.name_for(profile) == "native"
    assert type(registry.resolve(profile)).__name__ == "NativeProviderAdapter"
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "litellm")
    assert registry.name_for(profile) == "native"
    assert ProviderRegistry().name_for(profile) == "litellm"
    profile.capabilities.gateway_adapter = "native"
    assert ProviderRegistry().name_for(profile) == "native"
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "auto")
    with pytest.raises(ValueError):
        ProviderRegistry()


@pytest.mark.asyncio
async def test_isolated_pulls_missing_marks_and_close():
    async def run(wait):
        closed = []
        span = GatewayTiming(None, time.perf_counter())
        span.begin("native")

        async def stream():
            try:
                observe("connection_wait_ms", wait)
                await asyncio.sleep(0)
                mark("first_content_ms")
                yield 1
            finally:
                closed.append(True)

        async with aclosing(span.stream(stream(), 3)) as events:
            assert await anext(events) == 1
            mark("first_reasoning_ms")
        assert closed == [True]
        assert set(span.values) == {"connection_wait_ms", "first_content_ms"}
        assert span.values["connection_wait_ms"] == wait
        span.begin("litellm")
        assert not span.values

    await asyncio.gather(run(2), run(17))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stream", "generate", "health"])
async def test_registry_rejects_foreign_credential_before_lookup_or_charge(monkeypatch, operation):
    from uuid import uuid4

    from packages.model_gateway.errors import ModelGatewayError
    from packages.model_gateway.gateway import ModelGatewayService
    from tests.unit.test_model_gateway_service import FakeRepository, request, setup_chain

    context, profiles, credential = setup_chain()
    registry = ProviderRegistry()
    repository = FakeRepository(profiles, [credential])
    gateway = ModelGatewayService(repository, registry)
    credential.id = uuid4()
    monkeypatch.setattr(registry, "resolve", lambda _: pytest.fail("foreign adapter resolved"))
    if operation == "health":
        result = await gateway.health(context, profiles[0].id)
        assert result.failure_code
        return
    with pytest.raises(ModelGatewayError) as rejected:
        call = getattr(gateway, operation)(context, profiles[0].id, request())
        if operation == "stream":
            await anext(call)
        else:
            await call
    assert rejected.value.code.value == "AGENT_VERSION_MODEL_BINDING_INVALID"


@pytest.mark.asyncio
async def test_missing_legacy_extra_fails_before_reservation(monkeypatch):
    from packages.model_gateway.errors import ModelGatewayError
    from packages.model_gateway.gateway import ModelGatewayService
    from tests.unit.test_model_gateway_service import FakeRepository, request, setup_chain

    context, profiles, credential = setup_chain()
    profiles[0].capabilities["gateway_adapter"] = "litellm"
    registry = ProviderRegistry()
    gateway = ModelGatewayService(FakeRepository(profiles, [credential]), registry)

    def missing(_):
        raise ImportError("do not expose installation details")

    monkeypatch.setattr(registry, "resolve", missing)
    monkeypatch.setattr(gateway, "_reserve_attempt", lambda *a, **kw: pytest.fail("reserved"))
    with pytest.raises(ModelGatewayError) as exc:
        await gateway.generate(context, profiles[0].id, request())
    assert exc.value.code.value == "MODEL_PROVIDER_UNAVAILABLE"
    assert "details" not in str(exc.value)
