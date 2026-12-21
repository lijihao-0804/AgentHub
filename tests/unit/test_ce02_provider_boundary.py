"""Offline provider boundary and attempt ownership regressions for CE-02."""

import asyncio
import traceback

import httpx
import pytest
from openai import BadRequestError

from packages.agent_runtime.context_calibration import is_context_overflow_error
from packages.model_gateway.adapters.litellm import LiteLLMProviderAdapter
from packages.model_gateway.adapters.litellm.adapter import _normalize_error
from packages.model_gateway.circuit_breaker import ModelCircuitBreaker
from packages.model_gateway.errors import (
    MAX_RETRY_AFTER_SECONDS,
    ModelGatewayError,
    ModelGatewayErrorCode,
)
from packages.model_gateway.gateway import ModelGatewayService
from tests.unit.test_litellm_adapter import FakeCompletionClient
from tests.unit.test_model_gateway_service import FakeRepository, request, setup_chain


def sdk_error():
    response = httpx.Response(400, request=httpx.Request("POST", "https://provider.invalid"))
    return BadRequestError(
        "private-prompt",
        response=response,
        body={"error": {"code": "context_length_exceeded", "message": "private-prompt"}},
    )


@pytest.mark.parametrize(
    "message",
    [
        "This model's maximum context length is 8192 tokens.",
        "prompt is too long: 100 > 80",
        "Input length exceeds the limit",
        "The input token count (1280) exceeds the maximum number of tokens allowed (1024)",
    ],
)
def test_response_only_overflow(message):
    error = RuntimeError("opaque")
    error.response = httpx.Response(400, json={"error": {"message": message}})
    normalized = _normalize_error(error)
    assert is_context_overflow_error(normalized)
    assert message not in str(normalized)


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "invalid request"),
        (400, "context window must be an integer"),
        (400, "too many tokens per minute"),
        (400, "response_format unsupported"),
        (429, "context_length_exceeded"),
        (422, "prompt is too long"),
        (500, "context_length_exceeded"),
        (None, "context_length_exceeded"),
    ],
)
def test_no_compaction_for_other_errors(status, message):
    error = RuntimeError(message)
    error.status_code = status
    assert not is_context_overflow_error(_normalize_error(error))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["complete", "stream", "text", "tool"])
async def test_sdk_overflow_bypasses_gateway_retries_and_fallback(mode):
    async def chunks():
        yield {"choices": [{"delta": {"role": "assistant"}}]}
        if mode == "text":
            yield {"choices": [{"delta": {"content": "visible"}}]}
        if mode == "tool":
            yield {
                "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "f"}}]}}]
            }
        raise sdk_error()

    context, profiles, credential = setup_chain()
    client = (
        FakeCompletionClient(error=sdk_error())
        if mode == "complete"
        else FakeCompletionClient(response=chunks())
    )
    gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]), LiteLLMProviderAdapter(client)
    )
    events = []
    args = context, profiles[0].id, request(retry_attempts=2)
    with pytest.raises(ModelGatewayError) as caught:
        if mode == "complete":
            await gateway.generate(*args)
        else:
            async for event in gateway.stream(*args):
                events.append(event)
    visible = mode in ("text", "tool")
    assert bool(events) == visible
    assert caught.value.code is (
        ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
        if visible
        else ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED
    )
    assert is_context_overflow_error(caught.value) == (not visible)
    assert not caught.value.retryable
    assert "private-prompt" not in "".join(traceback.format_exception(caught.value))
    assert len(client.calls) == 1
    assert client.calls[0]["num_retries"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_denied_calls_cannot_release_another_requests_probe(stream):
    context, profiles, credential = setup_chain()
    profiles[0].fallback_profile_id = None
    breaker = ModelCircuitBreaker(failure_threshold=1, recovery_timeout_seconds=0)
    breaker.record_failure(credential.provider, profiles[0].model)
    started = asyncio.Event()
    calls = []

    class Blocked:
        async def acompletion(self, **kwargs):
            calls.append(kwargs)
            started.set()
            if len(calls) == 1:
                await asyncio.Event().wait()
            raise sdk_error()

    gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]),
        LiteLLMProviderAdapter(Blocked()),
        circuit_breaker=breaker,
    )

    async def run():
        args = context, profiles[0].id, request()
        if stream:
            return [event async for event in gateway.stream(*args)]
        return await gateway.generate(*args)

    probe = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        for _ in range(2):
            with pytest.raises(ModelGatewayError) as denied:
                await run()
            assert denied.value.code is ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE
        assert len(calls) == 1
    finally:
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
    assert breaker.allow(credential.provider, profiles[0].model)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1e200", MAX_RETRY_AFTER_SECONDS),
        ("Fri, 31 Dec 9999 23:59:59 GMT", MAX_RETRY_AFTER_SECONDS),
        ("nan", None),
        ("inf", None),
        ("-1", None),
        ("9" * 5000, None),
    ],
)
async def test_bounded_retry_after_including_jitter(raw, expected, monkeypatch):
    error = RuntimeError()
    error.status_code = 429
    error.headers = {"Retry-After": raw}
    normalized = _normalize_error(error)
    assert normalized.retry_after_seconds == expected
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr("packages.model_gateway.gateway.random.uniform", lambda a, b: b)
    await ModelGatewayService._wait_for_retry(None, normalized)
    assert delays == ([] if expected is None else [expected])


def test_litellm_typed_overflow_and_sdk_code_without_message():
    class ContextWindowExceededError(Exception):
        status_code = 400

    error = RuntimeError("opaque")
    error.status_code = "400"
    error.code = "context_length_exceeded"
    for failure in (ContextWindowExceededError("opaque"), error):
        assert is_context_overflow_error(_normalize_error(failure))


def test_unrelated_request_fields_are_not_overflow_evidence():
    error = RuntimeError("invalid parameter")
    error.status_code = 400
    error.body = {"request": {"content": "context_length_exceeded"}}
    assert _normalize_error(error).code is ModelGatewayErrorCode.MODEL_BAD_RESPONSE
