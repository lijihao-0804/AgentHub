"""Synthetic provider-policy checks. No requests leave this process."""

from dataclasses import replace

import pytest

from packages.model_gateway import effort
from packages.model_gateway.adapters.openai_compatible.request import build_request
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
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.provider_policy import (
    effective_mode,
    resolve_options,
    validate_profile_policy,
)

TEXT = ModelRequest((ModelMessage("user", "synthetic input"),))
MODES = ("off", "low", "high")
BEIJING = "https://test.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"


def route(provider="deepseek", modes=MODES, mode="auto", *, mapping=False):
    model, base = {
        "deepseek": ("deepseek-flash", "https://api.deepseek.com"),
        "openai": ("gpt-5.1", None),
        "openai-compatible": ("deepseek-v4.1-flash-1214", BEIJING),
    }[provider]
    caps = (
        {"reasoning_mode": mode, "reasoning_modes": list(modes)}
        if mapping
        else ModelCapabilities(reasoning_mode=mode, reasoning_modes=modes)
    )
    return (
        ModelProfile(model=model, temperature=1, max_tokens=321, capabilities=caps),
        ProviderCredential(provider=provider, base_url=base),
    )


@pytest.mark.parametrize("choice", [*MODES, "default"])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("provider", ["openai", "deepseek", "openai-compatible"])
def test_auto_wire_matches_fixed_and_preserves_output(monkeypatch, provider, stream, choice):
    monkeypatch.setattr(effort, "choose_effort", lambda request: choice)
    pair = route(provider, mapping=stream)
    validate_profile_policy(*pair)
    options = resolve_options(*pair, TEXT, stream=stream)
    assert effective_mode(options) == choice
    assert options == resolve_options(*route(provider, mode=choice), TEXT, stream=stream)
    body = build_request(*pair, TEXT, stream=stream)
    assert body.get("max_completion_tokens", body.get("max_tokens")) == 321
    assert body["messages"] == [{"role": "user", "content": "synthetic input"}]


@pytest.mark.parametrize("choice", ["low", "off"])
def test_undeclared_effort_does_not_cross_routes(monkeypatch, choice):
    monkeypatch.setattr(effort, "choose_effort", lambda request: choice)
    primary = route(modes=(choice,))
    fallback = route("openai-compatible", modes=("high",))
    for pair, expected in ((primary, choice), (fallback, "default"), (primary, choice)):
        assert effective_mode(resolve_options(*pair, TEXT, stream=True)) == expected


def test_high_never_replaced_by_speed_hint_or_fallback(monkeypatch):
    monkeypatch.setattr(effort, "choose_effort", lambda request: "high")
    request = replace(TEXT, prefer_immediate_text=True)
    assert resolve_options(*route(), request, stream=True) == {"reasoning_effort": "high"}
    with pytest.raises(ModelGatewayError) as exc:
        resolve_options(*route(modes=("low", "off")), request, stream=True)
    assert exc.value.code == ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH


@pytest.mark.parametrize(
    "changes",
    [
        {"tools": (ModelToolDefinition("lookup", {}),)},
        {"response_schema": StructuredOutputSchema("value", {})},
        {"messages": (ModelMessage("tool", "result", tool_call_id="token"),)},
        {"messages": (ModelMessage("assistant", tool_calls=(ModelToolCall("lookup", {}),)),)},
        {"required_capabilities": CapabilityRequirements(frozenset({"tool_calling"}))},
        {"required_capabilities": CapabilityRequirements(frozenset({"structured_output"}))},
        {"request_mode": AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING},
    ],
)
def test_auto_exclusions(monkeypatch, changes):
    monkeypatch.setattr(effort, "choose_effort", lambda _: pytest.fail("unexpected selection"))
    request = replace(TEXT, prefer_balanced_text=True, **changes)
    assert resolve_options(*route(), request, stream=True) == {}


def test_explicit_request_modes_and_historical_hints(monkeypatch):
    monkeypatch.setattr(effort, "choose_effort", lambda _: pytest.fail("unexpected selection"))
    profile, credential = route("openai-compatible", mapping=True)
    profile.capabilities["aliyun_deepseek_non_thinking"] = True
    for mode in (
        AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING,
        AliyunDeepSeekRequestMode.NON_THINKING,
    ):
        request = replace(TEXT, request_mode=mode)
        assert resolve_options(profile, credential, request, stream=False) == {
            "enable_thinking": False
        }
    for mode in (None, "default"):
        request = replace(TEXT, prefer_balanced_text=True)
        assert resolve_options(*route(mode=mode), request, stream=True) == {
            "reasoning_effort": "low"
        }
    assert effective_mode(resolve_options(*route(mode="high"), TEXT, stream=True)) == "high"


@pytest.mark.parametrize("options", [{}, {"enable_thinking": True}, {"reasoning_effort": "other"}])
def test_no_inferred_effort_or_untrusted_trace_labels(options):
    assert effective_mode(options) == "default"
