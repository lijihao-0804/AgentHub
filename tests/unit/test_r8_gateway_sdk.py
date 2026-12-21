import json

import pytest

from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter
from packages.model_gateway.circuit_breaker import ModelCircuitBreaker
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from tests.unit.test_g7_litellm_stream_end import REQUEST, USAGE, tool
from tests.unit.test_model_gateway_service import FakeRepository, request, setup_chain
from tests.unit.test_provider_http_egress import (
    _forbid_real_network,  # noqa: F401
    _http_response,
    _profile,
    _RecordingFactory,
    _Resolver,
    _stop_litellm_logging_worker,  # noqa: F401
    _stream_body,
)
from tests.unit.test_review_model_circuit import A, Client, _gateway


@pytest.mark.asyncio
async def test_local_timeout_cannot_open_another_tenants_route():
    breaker = ModelCircuitBreaker(failure_threshold=1)
    client = Client()
    a, ctx, pid, _ = _gateway(breaker, client, A)
    b, other, other_pid, _ = _gateway(breaker, Client(), A)

    async def timeout(**kwargs):
        raise TimeoutError

    client.acompletion = timeout
    with pytest.raises(ModelGatewayError) as caught:
        await a.generate(ctx, pid, request())
    assert caught.value.code == ModelGatewayErrorCode.MODEL_TIMEOUT
    with pytest.raises(ModelGatewayError) as blocked:
        await a.generate(ctx, pid, request())
    assert blocked.value.code == ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE
    assert (await b.generate(other, other_pid, request())).content == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,model", [("openai-compatible", "gpt-3.5-turbo"), ("deepseek", "deepseek-chat")]
)
@pytest.mark.parametrize("case", ["missing", "invalid", "valid", "tool", "empty", "eof"])
async def test_wire_usage_and_tool_fragments(provider, model, case):
    first, _, marker, _ = _stream_body(model).split(b"\n\n")

    def frame(data):
        chunk = json.loads(first[6:])
        chunk.update(data)
        for choice in chunk["choices"]:
            choice.update(index=0, finish_reason=None)
        return b"data: " + json.dumps(chunk).encode()

    frames = [first]
    if case in ("tool", "empty", "eof"):
        start = tool('{"x":"', True)
        start["choices"][0]["delta"]["tool_calls"][0].update(id="call_A", type="function")
        frames = [frame(start), frame(tool('[DONE]"}'))]
        if case == "empty":
            frames = [frame(tool("", True))]
    if case in ("invalid", "valid"):
        usage = USAGE if case == "valid" else {"prompt_tokens": 2}
        frames.append(frame({"choices": [], "usage": usage}))
    if case != "eof":
        frames.append(marker)
    body = b"\n\n".join([*frames, b""])
    factory = _RecordingFactory(_http_response(body, content_type="text/event-stream"))
    adapter = LiteLLMProviderAdapter(
        egress_policy=ProviderEgressPolicy(resolver=_Resolver(("8.8.8.8",))),
        egress_transport_factory=factory,
    )
    route = _profile(provider, base_url="https://compatible.example/v1", model=model)
    events = []

    async def consume():
        if case == "eof":
            ctx, profiles, credential = setup_chain()
            credential.provider = provider
            credential.base_url = route[1].base_url
            profiles[0].model = model
            gateway = ModelGatewayService(FakeRepository(profiles, [credential]), adapter)
            stream = gateway.stream(ctx, profiles[0].id, request(retry_attempts=2))
        else:
            stream = adapter.stream(*route, REQUEST)
        async for event in stream:
            events.append(event)

    if case in ("eof", "empty"):
        with pytest.raises(ModelGatewayError) as err:
            await consume()
        assert err.value.code == (
            ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED
            if case == "eof"
            else ModelGatewayErrorCode.MODEL_BAD_RESPONSE
        )
        assert len(factory.built) == 1
        assert events and all(e.tool_call_delta for e in events)
        return
    await consume()
    result = events[-1].response
    if case == "tool":
        (call,) = result.tool_calls
        assert (call.name, call.arguments, call.provider_tool_call_id) == (
            "lookup",
            {"x": "[DONE]"},
            "call_A",
        )
    if case == "valid":
        assert result.usage.total_tokens == 3 and result.cost_estimate.amount > 0
    else:
        assert result.usage is None and result.cost_estimate is None


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai-compatible", "deepseek"])
async def test_guarded_sdk_429_stays_credential_scoped(provider):
    factory = _RecordingFactory(
        _http_response(b'{"error":{"message":"limited","type":"rate_limit_error"}}', status=429)
    )
    adapter = LiteLLMProviderAdapter(
        egress_policy=ProviderEgressPolicy(resolver=_Resolver(("8.8.8.8",), ("8.8.8.8",))),
        egress_transport_factory=factory,
    )
    breaker = ModelCircuitBreaker(failure_threshold=1)
    for _ in range(2):
        ctx, profiles, credential = setup_chain()
        credential.provider = provider
        credential.base_url = "https://compatible.example/v1"
        profiles[0].fallback_profile_id = None
        gateway = ModelGatewayService(
            FakeRepository(profiles, [credential]), adapter, circuit_breaker=breaker
        )
        with pytest.raises(ModelGatewayError) as err:
            await gateway.generate(ctx, profiles[0].id, request())
        assert err.value.code == ModelGatewayErrorCode.MODEL_RATE_LIMITED
    assert len(factory.built) == 2
    assert all(len(item.backend.streams) == 1 for item in factory.built)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,model", [("openai-compatible", "gpt-3.5-turbo"), ("deepseek", "deepseek-chat")]
)
@pytest.mark.parametrize("reported", [None, {"prompt_tokens": 2}, USAGE])
async def test_completion_requires_wire_counts_for_estimation(provider, model, reported):
    from tests.unit.test_provider_http_egress import _completion_body

    body = json.loads(_completion_body(model))
    if reported is None:
        del body["usage"]
    else:
        body["usage"] = reported
    factory = _RecordingFactory(_http_response(json.dumps(body).encode()))
    adapter = LiteLLMProviderAdapter(
        egress_policy=ProviderEgressPolicy(resolver=_Resolver(("8.8.8.8",))),
        egress_transport_factory=factory,
    )
    route = _profile(provider, base_url="https://compatible.example/v1", model=model)
    result = await adapter.complete(*route, REQUEST)
    assert result.content == "guarded"
    if reported == USAGE:
        assert result.usage.total_tokens == 3
    else:
        assert result.usage is None and result.cost_estimate is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_adapter_preserves_terminal_dispatch_error(stream):
    from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError

    class Client:
        calls = 0

        async def acompletion(self, **kwargs):
            self.calls += 1
            raise ModelAttemptBudgetError("UNKNOWN_OUTCOME", "lost")

    client = Client()
    ctx, profiles, credential = setup_chain()
    credential.provider = "openai-compatible"
    gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]), LiteLLMProviderAdapter(client)
    )
    req = request(retry_attempts=2)
    with pytest.raises(ModelAttemptBudgetError) as err:
        if stream:
            _ = [e async for e in gateway.stream(ctx, profiles[0].id, req)]
        else:
            await gateway.generate(ctx, profiles[0].id, req)
    assert err.value.code == "UNKNOWN_OUTCOME"
    assert client.calls == 1
