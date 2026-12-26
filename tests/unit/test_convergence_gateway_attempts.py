"""Offline parity at the gateway boundary, including the consumer's last yield."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.model_gateway.adapters.litellm import adapter as sdk
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.contracts import ModelStreamEventType
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService, capture_rejected_model_responses
from packages.model_gateway.registry import ProviderRegistry
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.model_gateway.timing import mark_dispatch
from tests.unit.test_model_gateway_run_budget import RecordingAttemptBudget
from tests.unit.test_model_gateway_service import (
    FakeRepository,
    RecordingTraceSink,
    request,
    setup_chain,
)

pytestmark = pytest.mark.asyncio
USAGE = {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}
PRIVATE = "SYNTHETIC_PRIVATE_REPLY"


@pytest.fixture(params=["native", "litellm"])
def route(request, monkeypatch):
    ctx, profiles, credential = setup_chain()
    credential.provider = "openai-compatible"
    credential.base_url = "https://offline.invalid/v1"
    trace = RecordingTraceSink()
    budget = RecordingAttemptBudget([])
    case = SimpleNamespace(
        calls=[], behavior="ok", trace=trace, budget=budget, waiting=asyncio.Event()
    )

    async def dispatch(stream):
        mark_dispatch()
        case.calls.append(stream)
        if case.behavior == "wait":
            case.waiting.set()
            await asyncio.Future()
        if case.behavior == "rate" or (case.behavior == "retry" and len(case.calls) == 1):
            raise httpx.HTTPStatusError(
                PRIVATE,
                request=httpx.Request("POST", credential.base_url),
                response=httpx.Response(429),
            )
        if case.behavior == "malformed":
            raise httpx.RemoteProtocolError(PRIVATE)
        content = "" if case.behavior == "empty" and len(case.calls) == 1 else PRIVATE
        choice = {"delta" if stream else "message": {"content": content}, "index": 0}
        if case.behavior != "broken":
            choice["finish_reason"] = "stop"
        data = {"choices": [choice], "id": PRIVATE}
        if case.behavior != "unmetered":
            data["usage"] = USAGE
        return data

    async def native(req):
        stream = json.loads(req.content).get("stream", False)
        data = await dispatch(stream)
        if not stream:
            return httpx.Response(200, json=data)
        body = "data: " + json.dumps(data) + "\n\n"
        if case.behavior != "broken":
            body += "data: [DONE]\n\n"
        return httpx.Response(200, content=body)

    @asynccontextmanager
    async def bound(*args, **kwargs):
        yield SimpleNamespace(
            client=object(),
            base_url=credential.base_url,
            transport=SimpleNamespace(blocked_failure_code=None),
        )

    class Client:
        async def acompletion(self, **kwargs):
            assert kwargs["num_retries"] == 0
            data = await dispatch(kwargs["stream"])
            return [data] if kwargs["stream"] else data

    policy = ProviderEgressPolicy()
    registry = ProviderRegistry()
    registry.default = request.param
    monkeypatch.setattr(sdk, "guarded_sdk_client", bound)
    monkeypatch.setattr(sdk, "_cost_from_usage", lambda *_: None)
    registry._instances.update(
        native=NativeProviderAdapter(
            egress_policy=policy, egress_transport_factory=lambda *_: httpx.MockTransport(native)
        ),
        litellm=sdk.LiteLLMProviderAdapter(client=Client(), egress_policy=policy),
    )
    case.gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]), registry, trace, budget
    )
    case.ctx, case.profile = ctx, profiles[0]
    yield case
    for span in trace.spans:
        assert len(span.end_calls) == 1
        log = repr((span.initial_attributes, span.end_calls))
        assert all(word not in log for word in (PRIVATE, credential.secret, "hello"))


async def invoke(route, stream, retries=1):
    args = (route.ctx, route.profile.id, request(retry_attempts=retries))
    if stream:
        events = [event async for event in route.gateway.stream(*args)]
        return events[-1].response
    return await route.gateway.generate(*args)


@pytest.mark.parametrize("stream", [False, True])
async def test_empty_then_explicit_fallback_one_receipt_per_attempt(route, stream):
    route.behavior = "empty"
    with capture_rejected_model_responses() as rejected:
        response = await invoke(route, stream)
    assert response.content == PRIVATE and response.model == "fallback"
    assert len(rejected) == 1 and rejected[0].usage.total_tokens == 9
    assert route.calls == [stream, stream] and len(route.budget.reservations) == 2
    assert route.budget.unknown == []
    assert route.trace.names[-1] == "model.empty_response"
    assert [s.end_calls[0]["attributes"]["total_tokens"] for s in route.trace.spans] == [9, 9]
    assert route.trace.spans[0].end_calls[0]["attributes"]["attempt_count"] == 2


@pytest.mark.parametrize("stream", [False, True])
async def test_unconfirmed_wire_after_send_never_falls_back(route, stream):
    route.behavior = "malformed"
    with pytest.raises(ModelAttemptBudgetError) as exc:
        await invoke(route, stream, retries=3)
    assert exc.value.code == "UNKNOWN_OUTCOME" and PRIVATE not in str(exc.value)
    assert route.calls == [stream]
    assert len(route.budget.unknown) == 1 and route.budget.unknown == route.budget.reservations


async def test_close_on_completed_keeps_receipt_once(route):
    events = route.gateway.stream(route.ctx, route.profile.id, request())
    async for event in events:
        if event.event_type is ModelStreamEventType.COMPLETED:
            assert event.response.usage.total_tokens == 9
            await events.aclose()
            break
    [end] = route.trace.spans[0].end_calls
    assert end["status"] == "ok" and end["attributes"]["total_tokens"] == 9
    assert route.calls == [True] and not route.budget.unknown


async def test_broken_after_first_delta_is_terminal(route):
    route.behavior = "broken"
    events = route.gateway.stream(route.ctx, route.profile.id, request(retry_attempts=3))
    assert (await anext(events)).message_delta == PRIVATE
    with pytest.raises(ModelGatewayError) as exc:
        await anext(events)
    assert exc.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
    assert route.calls == [True] and len(route.budget.unknown) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_cancellation_preserves_one_unknown(route, stream):
    route.behavior = "wait"
    task = asyncio.create_task(invoke(route, stream, retries=3))
    try:
        await asyncio.wait_for(route.waiting.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert route.calls == [stream] and len(route.budget.unknown) == 1
    assert route.trace.spans[0].end_calls[0]["status"] == "cancelled"


@pytest.mark.parametrize("stream", [False, True])
async def test_limit_before_and_after_dispatch(route, stream):
    route.budget.failure_code = "RUN_BUDGET_EXCEEDED"
    with pytest.raises(ModelAttemptBudgetError):
        await invoke(route, stream)
    assert not route.calls and not route.budget.reservations
    assert route.trace.spans[0].end_calls[0]["attributes"]["attempt_count"] == 0
    route.budget.failure_code = None
    route.profile.fallback_profile_id = None
    route.behavior = "rate"
    with pytest.raises(ModelGatewayError) as exc:
        await invoke(route, stream)
    assert exc.value.code == ModelGatewayErrorCode.MODEL_RATE_LIMITED
    assert PRIVATE not in str(exc.value)
    assert route.calls == [stream] and len(route.budget.reservations) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_rejected_final_fence_is_a_hold_not_an_adapter_attempt(route, stream, monkeypatch):
    denial = ModelAttemptBudgetError("WORKSPACE_QUOTA_EXCEEDED", "Limit reached.")
    monkeypatch.setattr(
        "packages.model_gateway.gateway.check_dispatch", AsyncMock(side_effect=[None, denial])
    )
    with pytest.raises(ModelAttemptBudgetError) as exc:
        await invoke(route, stream, retries=3)
    assert exc.value is denial and not route.calls
    assert len(route.budget.reservations) == 1 and not route.budget.unknown
    assert route.trace.spans[0].end_calls[0]["attributes"]["attempt_count"] == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_explicit_rate_retry_has_its_own_hold(route, stream):
    route.behavior = "retry"
    response = await invoke(route, stream, retries=2)
    assert response.model == "primary" and route.calls == [stream, stream]
    first, retry = route.budget.reservations
    assert (first.attempt_kind.value, retry.attempt_kind.value) == ("MAIN_MODEL", "RETRY")
    assert route.budget.unknown == [first]
    [end] = route.trace.spans[0].end_calls
    assert end["attributes"]["attempt_count"] == 2
    assert end["attributes"]["total_tokens"] == 9


@pytest.mark.parametrize("stream", [False, True])
async def test_missing_usage_is_not_zero_cost(route, stream):
    route.behavior = "unmetered"
    response = await invoke(route, stream)
    assert response.usage is None and response.cost_estimate is None
    assert route.calls == [stream] and len(route.budget.reservations) == 1
    [end] = route.trace.spans[0].end_calls
    assert {"total_tokens", "estimated_cost"}.isdisjoint(end["attributes"])


async def test_close_after_delta_before_receipt_keeps_unknown(route):
    events = route.gateway.stream(route.ctx, route.profile.id, request(retry_attempts=3))
    assert (await anext(events)).message_delta == PRIVATE
    await events.aclose()
    assert route.calls == [True] and route.budget.unknown == route.budget.reservations
    [end] = route.trace.spans[0].end_calls
    assert end["status"] == "cancelled" and "total_tokens" not in end["attributes"]
