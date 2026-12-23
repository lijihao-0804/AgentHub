import json

import httpx
import pytest

from packages.model_gateway import timing
from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter, _StreamEnd
from packages.model_gateway.contracts import ModelStreamEventType, ModelUsage
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from tests.unit.test_litellm_adapter import FakeStreamClient, profile
from tests.unit.test_model_gateway_service import FakeRepository, request, setup_chain
from tests.unit.test_native_stream_g2 import Wire
from tests.unit.test_provider_http_egress import (
    _forbid_real_network,  # noqa: F401
    _stop_litellm_logging_worker,  # noqa: F401
    _stream_body,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai-compatible", "deepseek"])
@pytest.mark.parametrize("reasoning", [False, True])
@pytest.mark.parametrize(
    "refusal,refused",
    [("declined", True), (None, False), ("", False), (" \t\u200b\u2800", False)],
)
async def test_sdk_stream_refusal_survives_stop_without_bypassing_provider(
    provider, refusal, refused, reasoning
):
    context, profiles, credential = setup_chain()
    credential.provider = provider
    if provider == "openai-compatible":
        credential.base_url = "https://synthetic.invalid/v1"
    profiles[0].model = "deepseek-chat"
    profiles[1].model = "deepseek-reasoner"
    sent = []

    def respond(req):
        model = json.loads(req.content)["model"]
        sent.append(model)
        raw = _stream_body(model)
        if len(sent) == 1:
            delta = {"refusal": refusal}
            if reasoning:
                delta["reasoning_content"] = "private"
            raw = raw.replace(b'{"content":"streamed"}', json.dumps(delta).encode())
        split = raw.index(b"\n\n") + 2
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Wire(raw[:split], raw[split:]),
        )

    transport = httpx.MockTransport(respond)
    transport.blocked_failure_code = None
    adapter = LiteLLMProviderAdapter(
        egress_policy=ProviderEgressPolicy(), egress_transport_factory=lambda *_: transport
    )
    gateway = ModelGatewayService(FakeRepository(profiles, [credential]), adapter)
    events = [event async for event in gateway.stream(context, profiles[0].id, request())]
    assert sent == (["deepseek-chat"] if refused else ["deepseek-chat", "deepseek-reasoner"])
    assert events[-1].event_type == ModelStreamEventType.COMPLETED
    response = events[-1].response
    assert response.finish_reason == ("refusal" if refused else "stop")
    assert response.usage == ModelUsage(2, 1, 3)
    assert response.content == "".join(event.message_delta or "" for event in events)
    assert response.content in ({"", refusal} if refused else {"streamed"})


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["refusal", "content_filter"])
async def test_explicit_refusal_reason_survives_later_stop(reason):
    client = FakeStreamClient(
        [
            {"choices": [{"delta": {}, "finish_reason": reason}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]
    )
    events = [e async for e in LiteLLMProviderAdapter(client).stream(*profile(), request())]
    assert events[-1].response.finish_reason == reason


@pytest.mark.asyncio
async def test_refusal_delta_alone_does_not_confirm_stream_end():
    client = FakeStreamClient([{"choices": [{"delta": {"refusal": "declined"}}]}])
    with pytest.raises(ModelGatewayError) as exc:
        async for _ in LiteLLMProviderAdapter(client).stream(*profile(), request()):
            pass
    assert exc.value.code == ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED


@pytest.mark.parametrize("visible", ["中", "!", "😀"])
def test_first_content_requires_visible_delta(monkeypatch, visible):
    marks = []
    monkeypatch.setattr(timing, "mark", marks.append)
    end = _StreamEnd()

    def feed(delta):
        data = json.dumps({"choices": [{"delta": delta}]})
        end.feed(f"data: {data}\n\n".encode())

    feed({"reasoning_content": "private"})
    for text in ["", " \t\n", "\u200b\ufeff", "\u0301", "\u115f\u1160\u2800\u3164\uffa0"]:
        feed({"content": text})
    assert marks == ["first_reasoning_ms"]
    feed({"content": " " + visible})
    assert marks == ["first_reasoning_ms", "first_content_ms"]
    feed({"content": "again"})
    assert marks == ["first_reasoning_ms", "first_content_ms"]
