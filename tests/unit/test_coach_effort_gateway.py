"""Balanced Flash text requests through the installed SDK, with network I/O blocked."""

import json
from dataclasses import replace

import httpx
import pytest

from packages.model_gateway.adapters.litellm.adapter import LiteLLMProviderAdapter, _request_payload
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    CapabilityRequirements,
    ModelCapabilities,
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
FLASH = "deepseek-flash"
TEXT = ModelRequest(messages=(ModelMessage("user", "synthetic"),))
BALANCED = replace(TEXT, prefer_balanced_text=True)


@pytest.mark.parametrize("value", [None, 0, 1, "false", "true", [], {}])
def test_balanced_requires_bool(value):
    assert TEXT.prefer_balanced_text is False
    with pytest.raises(TypeError, match="prefer_balanced_text"):
        replace(TEXT, prefer_balanced_text=value)


def test_preferences_are_mutually_exclusive():
    with pytest.raises(ValueError, match="mutually exclusive"):
        replace(BALANCED, prefer_immediate_text=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base,model,enabled",
    [
        (ROOT, FLASH, True),
        (ROOT + "/v1", "deepseek/deepseek-flash", True),
        ("https://proxy.example/v1", FLASH, False),
        (ROOT, "deepseek-chat", False),
    ],
)
async def test_effort_survives_sdk_serialization(base, model, enabled):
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
    events = [event async for event in adapter.stream(*route, BALANCED)]
    assert events[-1].response.usage.total_tokens == 3
    ((url, body),) = bodies
    assert url == base + "/chat/completions"
    assert body["model"] == wire_model and body["stream"] is True
    assert body["stream_options"]["include_usage"] is True
    assert {
        "thinking",
        "enable_thinking",
        "prefer_immediate_text",
        "prefer_balanced_text",
        "extra_body",
    }.isdisjoint(body)
    if enabled:
        assert body["reasoning_effort"] == "low"
    else:
        assert "reasoning_effort" not in body


@pytest.mark.parametrize(
    "provider,base,model,stream",
    [
        ("deepseek", ROOT, FLASH, False),
        ("openai", ROOT, FLASH, True),
        ("openai-compatible", ROOT, FLASH, True),
        ("deepseek", ROOT, "deepseek-flash-latest", True),
        *[
            ("deepseek", base, FLASH, True)
            for base in (None, "", "http://api.deepseek.com", ROOT + ".example", ROOT + "/v1?x=1")
        ],
    ],
)
def test_other_routes_unchanged(provider, base, model, stream):
    route = _profile(provider, base_url=base, model=model)
    assert _request_payload(*route, BALANCED, stream=stream) == _request_payload(
        *route, TEXT, stream=stream
    )


@pytest.mark.parametrize(
    "options",
    [
        {"tools": (ModelToolDefinition("lookup", {}),)},
        {"response_schema": StructuredOutputSchema("item", {})},
        {"messages": (ModelMessage("tool", "ok", tool_call_id="id"),)},
        {"messages": (ModelMessage("assistant", "", tool_calls=(ModelToolCall("get", {}),)),)},
        {"request_mode": AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING},
        {"required_capabilities": CapabilityRequirements(frozenset({"tool_calling"}))},
        {"required_capabilities": CapabilityRequirements(frozenset({"structured_output"}))},
    ],
)
def test_non_plain_text_unchanged(options):
    route = _profile("deepseek", base_url=ROOT, model=FLASH)
    assert _request_payload(*route, replace(BALANCED, **options), stream=True) == _request_payload(
        *route, replace(TEXT, **options), stream=True
    )


def test_aliyun_selector_keeps_its_own_options():
    profile, credential = _profile(
        "openai-compatible",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        model="deepseek-v4.1-flash",
    )
    profile.capabilities = ModelCapabilities(aliyun_deepseek_non_thinking=True)
    selector = replace(BALANCED, request_mode=AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING)
    payload = _request_payload(profile, credential, selector, stream=True)
    assert payload["extra_body"] == {"enable_thinking": False}
    assert "reasoning_effort" not in payload
