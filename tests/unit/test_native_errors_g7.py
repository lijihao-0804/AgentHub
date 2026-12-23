"""Offline classification of native gateway failures."""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace

import httpcore
import httpx
import pytest

from packages.model_gateway.adapters.openai_compatible.errors import normalize_error
from packages.model_gateway.egress import TARGET_FORBIDDEN, ProviderEgressError
from packages.model_gateway.errors import EmptyModelResponseError, ModelGatewayError
from packages.model_gateway.errors import ModelGatewayErrorCode as Code
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError

PRIVATE = "synthetic-private-marker"


def _status(status, *, content=b"", headers=None):
    request = httpx.Request("POST", f"https://example.invalid/{PRIVATE}")
    response = httpx.Response(status, request=request, headers=headers, content=content)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        response.raise_for_status()
    return caught.value


def _check(error, code, retryable=False, delay=None):
    assert isinstance(error, ModelGatewayError)
    assert error.code is code
    assert error.retryable is retryable
    assert error.retry_after_seconds == delay
    assert PRIVATE not in repr((error, vars(error)))
    assert error.__cause__ is error.__context__ is error.__traceback__ is None


@pytest.mark.parametrize(
    "status,code,retryable",
    [
        (307, Code.MODEL_TARGET_FORBIDDEN, False),
        (400, Code.MODEL_BAD_RESPONSE, False),
        (401, Code.MODEL_AUTH_FAILED, False),
        (402, Code.MODEL_BAD_RESPONSE, False),
        (403, Code.MODEL_AUTH_FAILED, False),
        (404, Code.MODEL_BAD_RESPONSE, False),
        (408, Code.MODEL_TIMEOUT, True),
        (422, Code.MODEL_BAD_RESPONSE, False),
        (429, Code.MODEL_RATE_LIMITED, True),
        (500, Code.MODEL_PROVIDER_UNAVAILABLE, True),
        (503, Code.MODEL_PROVIDER_UNAVAILABLE, True),
        (504, Code.MODEL_PROVIDER_UNAVAILABLE, True),
    ],
)
def test_status_overrides_arbitrary_body(status, code, retryable):
    error = _status(
        status,
        content=f'{{"prompt":"429 context_length_exceeded response_format {PRIVATE}"}}'.encode(),
        headers={"Retry-After": "2.5"},
    )
    _check(normalize_error(error), code, retryable, 2.5 if retryable else None)


@pytest.mark.parametrize(
    "content,code",
    [
        (b'{"error":{"code":"input_too_long"}}', Code.MODEL_CONTEXT_LENGTH_EXCEEDED),
        (b'{"type":"context_window_exceeded"}', Code.MODEL_CONTEXT_LENGTH_EXCEEDED),
        (b'{"message":"Maximum context length is 8000"}', Code.MODEL_CONTEXT_LENGTH_EXCEEDED),
        (b'{"error":{"param":"response_format"}}', Code.MODEL_CAPABILITY_MISMATCH),
        (b'{"message":"unsupported json_schema"}', Code.MODEL_CAPABILITY_MISMATCH),
        (b'{"message":"unavailable now"}', Code.MODEL_BAD_RESPONSE),
        (b'{"error":{"type":[],"message":{}}}', Code.MODEL_BAD_RESPONSE),
        (b'{"code":"foo","code":"input_too_long"}', Code.MODEL_BAD_RESPONSE),
        (b"\xff", Code.MODEL_BAD_RESPONSE),
        (b"[" * 2000, Code.MODEL_BAD_RESPONSE),
        pytest.param(
            b" " * 65536 + b'{"code":"input_too_long"}', Code.MODEL_BAD_RESPONSE, id="oversized"
        ),
    ],
)
def test_explicit_rejection(content, code):
    for status in (400, 422):
        _check(normalize_error(_status(status, content=content)), code)


@pytest.mark.parametrize(
    "raw,delay",
    [("0", 0), ("999", 60), ("-1", None), ("inf", None), ("NaN", None), ("9" * 129, None)],
)
def test_retry_after(raw, delay):
    error = _status(429, headers={"retry-after": raw})
    _check(normalize_error(error), Code.MODEL_RATE_LIMITED, True, delay)


def test_retry_after_http_date_and_ambiguous_headers():
    future = format_datetime(datetime.now(UTC) + timedelta(hours=1), usegmt=True)
    error = _status(429, headers={"Retry-After": future})
    _check(normalize_error(error), Code.MODEL_RATE_LIMITED, True, 60)
    error = _status(429, headers=[("Retry-After", "1"), ("retry-after", "2")])
    _check(normalize_error(error), Code.MODEL_RATE_LIMITED, True)


@pytest.mark.asyncio
async def test_streamed_http_error_only_inspects_buffered_detail():
    async def chunks():
        yield b'{"error":{"code":"prompt_too_long",'
        yield f'"message":"{PRIVATE}"}}}}'.encode()

    request = httpx.Request("POST", f"https://example.invalid/{PRIVATE}")
    response = httpx.Response(400, request=request, content=chunks())
    with pytest.raises(httpx.HTTPStatusError) as unread:
        response.raise_for_status()
    _check(normalize_error(unread.value), Code.MODEL_BAD_RESPONSE)
    await response.aread()
    with pytest.raises(httpx.HTTPStatusError) as buffered:
        response.raise_for_status()
    _check(normalize_error(buffered.value), Code.MODEL_CONTEXT_LENGTH_EXCEEDED)


@pytest.mark.parametrize(
    "error,code,retryable",
    [
        (TimeoutError(PRIVATE), Code.MODEL_TIMEOUT, True),
        (httpx.ReadTimeout(PRIVATE), Code.MODEL_TIMEOUT, True),
        (httpcore.ReadTimeout(PRIVATE), Code.MODEL_TIMEOUT, True),
        (httpcore.PoolTimeout(PRIVATE), Code.MODEL_TIMEOUT, True),
        (httpx.ConnectError(PRIVATE), Code.MODEL_PROVIDER_UNAVAILABLE, True),
        (httpcore.ReadError(PRIVATE), Code.MODEL_PROVIDER_UNAVAILABLE, True),
        (httpcore.RemoteProtocolError(PRIVATE), Code.MODEL_BAD_RESPONSE, False),
        (httpx.RemoteProtocolError(PRIVATE), Code.MODEL_BAD_RESPONSE, False),
        (httpx.DecodingError(PRIVATE), Code.MODEL_BAD_RESPONSE, False),
        (ValueError(PRIVATE), Code.MODEL_BAD_RESPONSE, False),
        (ProviderEgressError(TARGET_FORBIDDEN), Code.MODEL_TARGET_FORBIDDEN, False),
    ],
)
def test_transport_and_protocol(error, code, retryable):
    _check(normalize_error(error), code, retryable)


def test_preserve_gateway_decisions_and_prioritize_guard_over_http_failure():
    bound = SimpleNamespace(transport=SimpleNamespace(blocked_failure_code=TARGET_FORBIDDEN))
    _check(normalize_error(_status(503), bound), Code.MODEL_TARGET_FORBIDDEN)
    budget = ModelAttemptBudgetError("UNKNOWN_OUTCOME", "Unknown outcome.")
    assert normalize_error(budget, bound) is budget
    for error in (
        ModelGatewayError(Code.MODEL_STREAM_INTERRUPTED),
        EmptyModelResponseError(output_limit_reached=True),
    ):
        assert normalize_error(error) is error
