"""Focused PLAT-02 tests for model/provider circuit breaking and throttling."""

from types import SimpleNamespace

import pytest

from packages.model_gateway.adapters.litellm.adapter import _normalize_error
from packages.model_gateway.circuit_breaker import ModelCircuitBreaker
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from tests.unit.test_model_gateway_service import (
    FakeAdapter,
    FakeRepository,
    request,
    response,
    setup_chain,
)


def test_circuit_breaker_is_scoped_to_provider_and_model_and_recovers() -> None:
    now = [0.0]
    breaker = ModelCircuitBreaker(
        failure_threshold=2,
        recovery_timeout_seconds=10.0,
        clock=lambda: now[0],
    )

    assert breaker.allow("Provider", "model-a")
    breaker.record_failure("Provider", "model-a")
    assert breaker.allow("provider", "model-a")
    breaker.record_failure("provider", "model-a")
    breaker.record_failure("provider", "model-a")
    assert not breaker.allow("provider", "model-a")
    assert breaker.allow("provider", "model-b")

    now[0] = 10.0
    assert breaker.allow("provider", "model-a")
    assert not breaker.allow("provider", "model-a")
    breaker.record_success("provider", "model-a")
    assert breaker.allow("provider", "model-a")

    breaker.record_failure("provider", "model-a")
    now[0] = 20.0
    assert breaker.allow("provider", "model-a")
    breaker.release_probe("provider", "model-a")
    assert breaker.allow("provider", "model-a")


@pytest.mark.asyncio
async def test_open_primary_is_short_circuited_across_requests() -> None:
    context, profiles, credential = setup_chain()
    adapter = FakeAdapter()
    adapter.complete_outcomes = {
        "primary": [ModelGatewayError(ModelGatewayErrorCode.MODEL_TIMEOUT, retryable=True)],
        "fallback": [response("first fallback"), response("second fallback")],
    }
    breaker = ModelCircuitBreaker(failure_threshold=1, recovery_timeout_seconds=60.0)
    gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]), adapter, circuit_breaker=breaker
    )

    first = await gateway.generate(context, profiles[0].id, request())
    second = await gateway.generate(context, profiles[0].id, request())

    assert first.content == "first fallback"
    assert second.content == "second fallback"
    assert adapter.complete_calls == ["primary", "fallback", "fallback"]


@pytest.mark.asyncio
async def test_retry_after_is_respected_before_the_next_attempt(monkeypatch) -> None:
    context, profiles, credential = setup_chain()
    adapter = FakeAdapter()
    adapter.complete_outcomes = {
        "primary": [
            ModelGatewayError(
                ModelGatewayErrorCode.MODEL_RATE_LIMITED,
                retryable=True,
                retry_after_seconds=2.0,
            ),
            response("primary recovered"),
        ],
    }
    gateway = ModelGatewayService(FakeRepository(profiles, [credential]), adapter)
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("packages.model_gateway.gateway.asyncio.sleep", record_sleep)
    monkeypatch.setattr("packages.model_gateway.gateway.random.uniform", lambda _a, _b: 0.0)

    result = await gateway.generate(context, profiles[0].id, request(retry_attempts=2))

    assert result.content == "primary recovered"
    assert sleeps == [2.0]
    assert adapter.complete_calls == ["primary", "primary"]


@pytest.mark.asyncio
async def test_late_success_cannot_steal_half_open_probe():
    context, profiles, credential = setup_chain()
    breaker = ModelCircuitBreaker(failure_threshold=1, recovery_timeout_seconds=0)
    adapter = FakeAdapter()

    async def complete(profile, cred, req):
        breaker.record_failure(cred.provider, profile.model)
        assert breaker.allow(cred.provider, profile.model)
        return response("late")

    adapter.complete = complete
    gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]), adapter, circuit_breaker=breaker
    )
    await gateway.generate(context, profiles[0].id, request())
    assert not breaker.allow(credential.provider, profiles[0].model)


def test_litellm_retry_after_header_is_carried_without_exposing_error_text() -> None:
    error = RuntimeError("provider response contains secret-value")
    error.status_code = 429
    error.response = SimpleNamespace(headers={"Retry-After": "3"})

    normalized = _normalize_error(error)

    assert normalized.code is ModelGatewayErrorCode.MODEL_RATE_LIMITED
    assert normalized.retry_after_seconds == 3.0
    assert "secret-value" not in str(normalized)


def test_old_failure_cannot_reopen_recovered_circuit():
    breaker = ModelCircuitBreaker(failure_threshold=1, recovery_timeout_seconds=0)
    stale = breaker.acquire("provider", "model")
    breaker.record_failure(*breaker.acquire("provider", "model"))
    breaker.record_success(*breaker.acquire("provider", "model"))
    breaker.record_failure(*stale)
    # Both callers should enter a healthy circuit, with no half-open contention.
    assert breaker.acquire("provider", "model") is not None
    assert breaker.acquire("provider", "model") is not None


@pytest.mark.asyncio
async def test_half_open_burst_admits_one_primary_and_falls_back_for_peers():
    import asyncio

    context, profiles, credential = setup_chain()
    breaker = ModelCircuitBreaker(failure_threshold=1, recovery_timeout_seconds=0)
    breaker.record_failure(credential.provider, profiles[0].model)
    entered, release = asyncio.Event(), asyncio.Event()
    adapter = FakeAdapter()

    async def complete(profile, cred, req):
        if profile.id == profiles[0].id:
            entered.set()
            await release.wait()
            return response("primary")
        return response("fallback")

    adapter.complete = complete
    gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]), adapter, circuit_breaker=breaker
    )

    async def call():
        return (await gateway.generate(context, profiles[0].id, request())).content

    async with asyncio.timeout(5):
        probe = asyncio.create_task(call())
        try:
            await entered.wait()
            assert await asyncio.gather(*(call() for _ in range(64))) == ["fallback"] * 64
        finally:
            release.set()
            assert await probe == "primary"
        assert await call() == "primary"
