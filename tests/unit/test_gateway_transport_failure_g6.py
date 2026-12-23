"""Observe an ambiguous dispatch at the span boundary without sending traffic."""

import httpcore
import httpx
import pytest

from packages.model_gateway.adapters.openai_compatible.errors import normalize_error
from packages.model_gateway.adapters.openai_compatible.response import decode_object
from packages.model_gateway.contracts import ModelStreamEvent, ModelStreamEventType
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.model_gateway.timing import mark_dispatch
from tests.unit.test_model_gateway_run_budget import RecordingAttemptBudget
from tests.unit.test_model_gateway_service import RecordingTraceSink, request, response
from tests.unit.test_plat04_quota import configured


class _Provider:
    def __init__(self, *outcomes):
        self.calls = []
        self.outcomes = iter(outcomes)

    async def complete(self, profile, *_):
        self.calls.append(profile.model)
        outcome = next(self.outcomes)
        if outcome == "retry":
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_TIMEOUT, retryable=True)
        mark_dispatch()
        if outcome == "malformed":
            decode_object(b'{"PRIVATE"')
        if outcome == "unknown":
            raise ModelAttemptBudgetError("UNKNOWN_OUTCOME", "timeout protocol PRIVATE")
        if outcome == "opaque":
            raise RuntimeError("timeout protocol PRIVATE")
        if outcome == "wrapped":
            try:
                raise RuntimeError("timeout protocol PRIVATE")
            except RuntimeError as error:
                raise normalize_error(error) from None
        if outcome == "payment":
            try:
                httpx.Response(
                    402, request=httpx.Request("POST", "https://example.invalid/PRIVATE")
                ).raise_for_status()
            except httpx.HTTPStatusError as error:
                raise normalize_error(error) from None
        if outcome == "wire":
            try:
                raise httpcore.RemoteProtocolError("PRIVATE")
            except httpcore.RemoteProtocolError as error:
                raise normalize_error(error) from None
        if outcome == "http_timeout":
            raise httpx.ReadTimeout("PRIVATE")
        if outcome == "http_protocol":
            raise httpx.RemoteProtocolError("PRIVATE")
        if outcome == "deadline":
            raise TimeoutError("PRIVATE")
        if isinstance(outcome, ModelGatewayErrorCode):
            raise ModelGatewayError(outcome, retryable=True, message="timeout protocol PRIVATE")
        return response(profile.model)

    async def stream(self, *args):
        yield ModelStreamEvent(
            event_type=ModelStreamEventType.COMPLETED, response=await self.complete(*args)
        )


async def _invoke(gateway, context, profile_id, operation):
    args = (context, profile_id, request(retry_attempts=3))
    if operation == "generate":
        return await gateway.generate(*args)
    events = [event async for event in gateway.stream(*args)]
    return events[-1].response


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "stream"])
@pytest.mark.parametrize(
    "quota,outcome,expected",
    [
        (False, "deadline", "timeout"),
        (True, "deadline", "timeout"),
        (False, ModelGatewayErrorCode.MODEL_TIMEOUT, "timeout"),
        (True, ModelGatewayErrorCode.MODEL_TIMEOUT, "timeout"),
        (True, "malformed", "protocol"),
        (True, ModelGatewayErrorCode.MODEL_BAD_RESPONSE, "protocol"),
        (True, ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED, None),
        (False, ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED, None),
        (False, ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE, None),
        (True, ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE, None),
        (True, "opaque", None),
        (True, "wrapped", None),
        (True, "payment", None),
        (True, "wire", "protocol"),
        (True, "http_timeout", "timeout"),
        (True, "http_protocol", "protocol"),
        (True, "unknown", None),
    ],
)
async def test_unknown_preserves_only_evidenced_cause(operation, quota, outcome, expected):
    gateway, context, pid, redis, _ = configured()
    if not quota:
        gateway.workspace_quota = None
    gateway.adapter = provider = _Provider(outcome)
    gateway.trace_sink = trace = RecordingTraceSink()
    gateway.attempt_budget = budget = RecordingAttemptBudget([])
    with pytest.raises(ModelAttemptBudgetError) as caught:
        await _invoke(gateway, context, pid, operation)
    assert caught.value.code == "UNKNOWN_OUTCOME"
    assert provider.calls == ["primary"]
    assert len(budget.reservations) == 1 and budget.unknown == budget.reservations
    assert redis.eval.await_count == redis.zrem.await_count == int(quota)
    [span] = trace.spans
    [end] = span.end_calls
    assert end["status"] == "error" and end["failure_code"] == "UNKNOWN_OUTCOME"
    fields = end["attributes"]
    assert fields["attempt_count"] == 1 and fields["fallback_used"] is False
    assert fields["operation"] == operation
    assert fields.get("transport_failure") == expected
    assert ("transport_failure" in fields) == (expected is not None)
    assert "PRIVATE" not in repr(end)
    assert "estimated_cost" not in fields


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "stream"])
@pytest.mark.parametrize("final", ["success", "unknown"])
async def test_pre_send_timeout_does_not_label_the_next_attempt(operation, final):
    gateway, context, pid, _, _ = configured()
    gateway.workspace_quota = None
    gateway.adapter = provider = _Provider("retry", final)
    gateway.trace_sink = trace = RecordingTraceSink()
    gateway.attempt_budget = budget = RecordingAttemptBudget([])
    if final == "success":
        assert (await _invoke(gateway, context, pid, operation)).content == "primary"
    else:
        with pytest.raises(ModelAttemptBudgetError) as caught:
            await _invoke(gateway, context, pid, operation)
        assert caught.value.code == "UNKNOWN_OUTCOME"
    assert provider.calls == ["primary", "primary"]
    assert len(budget.reservations) == 2
    assert budget.unknown == budget.reservations[: 1 if final == "success" else 2]
    [end] = trace.spans[0].end_calls
    assert end["attributes"]["attempt_count"] == 2
    assert "transport_failure" not in end["attributes"]
