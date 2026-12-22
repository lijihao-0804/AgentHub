"""Official Flash text preference, offline through the installed SDK."""

import json
from dataclasses import replace

import httpx
import pytest

from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter, _request_payload
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    CapabilityRequirements,
    ModelMessage,
    ModelRequest,
    ModelToolCall,
    ModelToolDefinition,
    StructuredOutputSchema,
)
from tests.unit.test_provider_http_egress import (
    _forbid_real_network,  # noqa: F401
    _profile,
    _stop_litellm_logging_worker,  # noqa: F401
    _stream_body,
)

ROOT = "https://api.deepseek.com"
MODEL = "deepseek-flash"
TEXT = ModelRequest(messages=(ModelMessage("user", "synthetic"),))
PREFERRED = replace(TEXT, prefer_immediate_text=True)


@pytest.mark.parametrize("value", [None, 0, 1, "true", "false", [], {}])
def test_strict_bool(value):
    assert TEXT.prefer_immediate_text is False
    with pytest.raises(TypeError, match="prefer_immediate_text"):
        replace(TEXT, prefer_immediate_text=value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base,model,request_text,enabled",
    [
        (ROOT, MODEL, PREFERRED, True),
        (ROOT + "/v1", "deepseek/deepseek-flash", PREFERRED, True),
        (ROOT, MODEL, TEXT, False),
        ("https://proxy.example/v1", MODEL, PREFERRED, False),
        (ROOT, "deepseek-chat", PREFERRED, False),
    ],
)
async def test_final_sdk_body(base, model, request_text, enabled):
    bodies = []
    wire_model = model.removeprefix("deepseek/")

    class Wire(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _stream_body(wire_model)

    def respond(request):
        bodies.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Wire())

    transport = httpx.MockTransport(respond)
    transport.blocked_failure_code = None
    adapter = LiteLLMProviderAdapter(egress_transport_factory=lambda *_: transport)
    route = _profile("deepseek", base_url=base, model=model)
    events = [event async for event in adapter.stream(*route, request_text)]
    assert events[-1].response.usage.total_tokens == 3
    ((url, body),) = bodies
    assert url == base + "/chat/completions"
    assert body["model"] == wire_model and body["stream"] is True
    assert body["stream_options"]["include_usage"] is True
    assert {
        "prefer_immediate_text",
        "extra_body",
        "enable_thinking",
        "reasoning_effort",
    }.isdisjoint(body)
    if enabled:
        assert body["thinking"] == {"type": "disabled"}
    else:
        assert "thinking" not in body


@pytest.mark.parametrize(
    "base",
    [
        None,
        "",
        "http://api.deepseek.com",
        ROOT + ".example",
        ROOT + ":443",
        ROOT + "/v2",
        ROOT + "/v1/chat/completions",
        ROOT + "/v1?x=1",
        ROOT + "#x",
        "https://user@api.deepseek.com",
        ROOT + "@proxy.example",
        ROOT + "/%76%31",
    ],
)
def test_endpoint_must_be_explicit(base):
    route = _profile("deepseek", base_url=base, model=MODEL)
    assert _request_payload(*route, PREFERRED, stream=True) == _request_payload(
        *route, TEXT, stream=True
    )


@pytest.mark.parametrize(
    "provider,model,stream,options",
    [
        ("openai-compatible", MODEL, True, {}),
        ("openai", MODEL, True, {}),
        ("deepseek", "deepseek-flash-latest", True, {}),
        ("deepseek", "deepseek-v4-flash", True, {}),
        ("deepseek", MODEL, False, {}),
        ("deepseek", MODEL, True, {"tools": (ModelToolDefinition("lookup", {}),)}),
        ("deepseek", MODEL, True, {"response_schema": StructuredOutputSchema("item", {})}),
        ("deepseek", MODEL, True, {"messages": (ModelMessage("tool", "ok", tool_call_id="id"),)}),
        (
            "deepseek",
            MODEL,
            True,
            {
                "messages": (
                    ModelMessage("assistant", "", tool_calls=(ModelToolCall("lookup", {}),)),
                )
            },
        ),
        (
            "deepseek",
            MODEL,
            True,
            {"request_mode": AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING},
        ),
        *[
            (
                "deepseek",
                MODEL,
                True,
                {"required_capabilities": CapabilityRequirements(frozenset({cap}))},
            )
            for cap in ("tool_calling", "structured_output")
        ],
    ],
)
def test_ineligible_attempt_unchanged(provider, model, stream, options):
    route = _profile(provider, base_url=ROOT, model=model)
    default = replace(TEXT, **options)
    preferred = replace(default, prefer_immediate_text=True)
    assert _request_payload(*route, preferred, stream=stream) == _request_payload(
        *route, default, stream=stream
    )
