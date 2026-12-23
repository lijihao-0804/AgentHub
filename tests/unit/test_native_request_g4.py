"""Offline checks of the native Chat Completions wire body."""

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from packages.model_gateway.adapters.openai_compatible.request import build_request
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode as Mode,
)
from packages.model_gateway.contracts import (
    CapabilityRequirements,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelToolCall,
    ModelToolDefinition,
    StructuredOutputSchema,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential

ROOT = "https://api.deepseek.com"
BEIJING = "https://test.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
SNAPSHOT = "deepseek-v4.1-flash-1214"
TEXT = ModelRequest((ModelMessage("user", "test"),))
TOOL = ModelToolDefinition("lookup", {"type": "object"}, "find")
CALL = ModelMessage("assistant", tool_calls=(ModelToolCall("lookup", {"z": 1, "a": 2}, "t"),))
RESULT = ModelMessage("tool", "found", tool_call_id="t")
SCHEMA = StructuredOutputSchema("answer", {"type": "object"}, strict=False)
OPTIONS = {"thinking", "reasoning_effort", "enable_thinking"}


def body(
    request=TEXT, *, provider="deepseek", model="deepseek-flash", base=ROOT, caps=None, stream=True
):
    profile = ModelProfile(
        model=model, temperature=Decimal("0.25"), max_tokens=37, capabilities=caps or {}
    )
    credential = ProviderCredential(provider=provider, base_url=base)
    return build_request(profile, credential, request, stream=stream)


@pytest.mark.parametrize(
    "provider,model,expected",
    [
        ("openai", "openai/gpt-4o", "gpt-4o"),
        ("openai_compatible", "openai/org/model", "org/model"),
        ("openai-compatible", "deepseek/model", "deepseek/model"),
        ("deepseek", "deepseek/deepseek-flash", "deepseek-flash"),
        ("deepseek", "deepseek-chat", "deepseek-chat"),
    ],
)
def test_only_wire_fields(provider, model, expected):
    result = body(provider=provider, model=model, stream=False, caps={"extra_body": {"x": 1}})
    assert json.loads(json.dumps(result)) == {
        "model": expected,
        "messages": [{"role": "user", "content": "test"}],
        "temperature": 0.25,
        "max_tokens": 37,
        "stream": False,
    }


def test_unsupported_provider():
    with pytest.raises(ModelGatewayError) as exc:
        body(provider="unsupported")
    assert exc.value.code == ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE


@pytest.mark.parametrize(
    "flag,expected",
    [
        ("prefer_immediate_text", {"thinking": {"type": "disabled"}}),
        ("prefer_balanced_text", {"reasoning_effort": "low"}),
    ],
)
def test_official_text_stream_only(flag, expected):
    preferred = replace(TEXT, **{flag: True})
    for base in (ROOT, ROOT + "/v1"):
        result = body(preferred, model="deepseek/deepseek-flash", base=base)
        assert result == {**body(), **expected}
        assert result["stream_options"] == {"include_usage": True}
    for route in (
        {"provider": "openai-compatible"},
        {"provider": "openai"},
        {"base": None},
        {"base": ROOT + ".example"},
        {"base": ROOT + "/v1?x=1"},
        {"model": "deepseek-chat"},
        {"stream": False},
    ):
        assert body(preferred, **route) == body(TEXT, **route)
    for change in (
        {"tools": (TOOL,)},
        {"response_schema": SCHEMA},
        {"messages": (CALL,)},
        {"messages": (RESULT,)},
        {"request_mode": Mode.SELECTOR_NON_THINKING},
        {"required_capabilities": CapabilityRequirements(frozenset({"tool_calling"}))},
        {"required_capabilities": CapabilityRequirements(frozenset({"structured_output"}))},
    ):
        assert OPTIONS.isdisjoint(body(replace(preferred, **change)))


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("model", [SNAPSHOT, "deepseek-v4.1-flash-1017"])
def test_aliyun_strict_mode(stream, model):
    route = dict(provider="openai-compatible", base=BEIJING, model=model, stream=stream)
    request = replace(TEXT, request_mode=Mode.NON_THINKING, prefer_balanced_text=True)
    assert body(request, **route) == {**body(**route), "enable_thinking": False}


@pytest.mark.parametrize(
    "change",
    [
        {"base": BEIJING + "?q=1"},
        {"base": BEIJING + "#x"},
        {"base": ROOT},
        {"base": BEIJING.replace("https:", "http:")},
        {"base": None},
        {"base": BEIJING.replace(".com/", ".com:443/")},
        {"base": "https://[bad"},
        {"model": "deepseek-v4.1-flash"},
        {"model": "openai/" + SNAPSHOT},
        {"provider": "openai"},
        {"provider": "deepseek"},
    ],
)
def test_strict_mode_rejects_route_mismatch(change):
    route = {"provider": "openai-compatible", "base": BEIJING, "model": SNAPSHOT, **change}
    with pytest.raises(ModelGatewayError) as exc:
        body(replace(TEXT, request_mode=Mode.NON_THINKING), **route)
    assert exc.value.code == ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH


@pytest.mark.parametrize(
    "caps",
    [{"aliyun_deepseek_non_thinking": True}, ModelCapabilities(aliyun_deepseek_non_thinking=True)],
)
def test_selector_requires_explicit_supported_route(caps):
    request = replace(TEXT, request_mode=Mode.SELECTOR_NON_THINKING)
    route = dict(provider="openai_compatible", model="deepseek-v4.1-flash", base=BEIJING, caps=caps)
    assert body(request, **route) == {**body(**route), "enable_thinking": False}
    for change in (
        {"base": None},
        {"provider": "openai"},
        {"model": "other"},
        {"caps": {"aliyun_deepseek_non_thinking": 1}},
    ):
        assert OPTIONS.isdisjoint(body(request, **{**route, **change}))


def test_replay_cache_and_structured_output_are_per_attempt():
    request = replace(
        TEXT,
        tools=(TOOL,),
        response_schema=SCHEMA,
        messages=(ModelMessage("system", "sys"), CALL, RESULT, *TEXT.messages),
    )
    original = body(request)
    result = body(request, caps={"explicit_prompt_cache": True})
    assert body(request) == original
    assert result["response_format"] == {
        "type": "json_schema",
        "json_schema": {"schema": {"type": "object"}, "strict": False, "name": "answer"},
    }
    assert result["tools"][0]["function"]["parameters"] == {"type": "object"}
    system, assistant, tool, last = result["messages"]
    assert assistant["tool_calls"] == [
        {
            "type": "function",
            "id": "t",
            "function": {"name": "lookup", "arguments": '{"a":2,"z":1}'},
        }
    ]
    assert tool["tool_call_id"] == "t"
    for block in (system["content"][0], tool["content"][0], result["tools"][0]):
        assert block["cache_control"] == {"type": "ephemeral"}
    assert last == {"role": "user", "content": "test"}
