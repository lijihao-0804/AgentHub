"""Synthetic profiles only. No provider clients or environment settings."""

from dataclasses import replace

import pytest

from packages.model_gateway.adapters.openai_compatible.request import build_request
from packages.model_gateway.capabilities import capabilities_from_mapping
from packages.model_gateway.contracts import AliyunDeepSeekRequestMode as Mode
from packages.model_gateway.contracts import ModelMessage, ModelRequest
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.provider_policy import resolve_options, validate_profile_policy

ROOT = "https://api.deepseek.com"
BEIJING = "https://unit.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
SNAPSHOT = "deepseek-v4.1-flash-1214"
TEXT = ModelRequest((ModelMessage("user", "sample"),))
LOW = replace(TEXT, prefer_balanced_text=True)
OFF = replace(TEXT, prefer_immediate_text=True)
SELECT = replace(TEXT, request_mode=Mode.SELECTOR_NON_THINKING)
STRICT = replace(TEXT, request_mode=Mode.NON_THINKING)


def route(caps, provider="deepseek", model="deepseek-flash", base=ROOT, *, typed=False):
    return (
        ModelProfile(
            model=model,
            temperature=1,
            max_tokens=32,
            capabilities=capabilities_from_mapping(caps) if typed else caps,
        ),
        ProviderCredential(provider=provider, base_url=base),
    )


def fixed(mode):
    return {"reasoning_mode": mode, "reasoning_modes": [mode]}


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize(
    "provider,model,base,mode,expected",
    [
        (
            "deepseek",
            "deepseek/deepseek-flash",
            ROOT + "/v1",
            "off",
            {"thinking": {"type": "disabled"}},
        ),
        ("deepseek", "deepseek-flash", ROOT, "low", {"reasoning_effort": "low"}),
        ("deepseek", "deepseek-flash", ROOT, "high", {"reasoning_effort": "high"}),
        ("openai_compatible", SNAPSHOT, BEIJING, "off", {"enable_thinking": False}),
        ("openai", "openai/o3-mini", None, "high", {"reasoning_effort": "high"}),
        ("openai", "gpt-5", "https://api.openai.com/v1", "low", {"reasoning_effort": "low"}),
        ("openai", "gpt-5.1", None, "off", {"reasoning_effort": "none"}),
    ],
)
def test_fixed_options_are_exact(typed, provider, model, base, mode, expected):
    pair = route(
        {**fixed(mode), "max_output_tokens": 32, "extra_body": {"x": 1}},
        provider,
        model,
        base,
        typed=typed,
    )
    assert validate_profile_policy(*pair) is None
    for stream in (True, False):
        assert resolve_options(*pair, TEXT, stream=stream) == expected


@pytest.mark.parametrize(
    "caps",
    [
        {"reasoning_mode": "off"},
        {"reasoning_mode": "low", "reasoning_modes": ["off"]},
        {"reasoning_modes": ["max"]},
        {"reasoning_modes": "off"},
        {"reasoning_modes": ["off", "off"]},
        {"gateway_adapter": "other"},
        {"max_output_tokens": 31},
        {"max_context_tokens": 31},
        {
            "context_metadata": {
                "schema_version": 1,
                "deployment_id": "unit",
                "resolved_model": "deepseek-flash",
                "source_version": "unit",
                "max_output_tokens": 31,
                "output_reserve_semantics": "INCLUDES_REASONING",
            }
        },
        {"max_output_tokens": False},
        {"stream_usage": 0},
        {"max_output_tokens": 40, "max_context_tokens": 36},
    ],
)
def test_reject_invalid_declarations_before_dispatch(caps):
    pair = route(caps)
    with pytest.raises(ModelGatewayError) as err:
        validate_profile_policy(*pair)
    assert err.value.code == ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH
    with pytest.raises(ModelGatewayError):
        resolve_options(*pair, TEXT, stream=False)


@pytest.mark.parametrize(
    "provider,model,base,mode",
    [
        ("deepseek", "deepseek-flash", ROOT + ".example", "off"),
        ("deepseek", "deepseek-chat", ROOT, "low"),
        ("deepseek", "deepseek-flash", "", "low"),
        ("openai-compatible", "deepseek-flash", ROOT, "off"),
        ("openai-compatible", "deepseek-v4.1-flash", BEIJING, "high"),
        ("openai-compatible", "openai/" + SNAPSHOT, BEIJING, "low"),
        ("openai-compatible", SNAPSHOT, BEIJING.replace("beijing", "shanghai"), "low"),
        ("openai-compatible", SNAPSHOT, BEIJING + "?x=1", "off"),
        ("openai-compatible", SNAPSHOT, BEIJING.replace("unit.", "fake.unit."), "off"),
        ("openai-compatible", "deepseek-v4.1-flash-1017", BEIJING, "off"),
        ("openai", "gpt-5", None, "off"),
        ("openai", "gpt-4o", None, "low"),
        ("openai", "gpt-5", ROOT, "low"),
        ("openai-compatible", "o3-mini", "https://api.openai.com/v1", "high"),
    ],
)
def test_reject_even_unused_modes(provider, model, base, mode):
    pair = route({"reasoning_modes": [mode]}, provider, model, base)
    with pytest.raises(ModelGatewayError):
        validate_profile_policy(*pair)


@pytest.mark.parametrize("mode", [None, "default", "auto"])
def test_keep_default_hints_and_aliyun_modes(mode):
    pair = route({"reasoning_mode": mode, "reasoning_modes": ["high"]})
    # Auto only permits declared modes, so the legacy preference cannot
    # force a low request through a high-only release.
    expected = {} if mode == "auto" else {"reasoning_effort": "low"}
    assert resolve_options(*pair, LOW, stream=True) == expected
    assert resolve_options(*pair, OFF, stream=False) == {}
    assert resolve_options(*pair, TEXT, stream=True) == {}
    aliyun = route(
        {"reasoning_mode": mode, "aliyun_deepseek_non_thinking": True},
        "openai-compatible",
        SNAPSHOT,
        BEIJING,
    )
    for request in (SELECT, STRICT):
        assert resolve_options(*aliyun, request, stream=False) == {"enable_thinking": False}


def test_conflict_and_agreement():
    pair = route(fixed("low"))
    assert resolve_options(*pair, LOW, stream=True) == {"reasoning_effort": "low"}
    for request in (STRICT, OFF):
        with pytest.raises(ModelGatewayError):
            resolve_options(*pair, request, stream=True)
    aliyun = route(fixed("off"), "openai-compatible", SNAPSHOT, BEIJING)
    assert resolve_options(*aliyun, STRICT, stream=True) == {"enable_thinking": False}


@pytest.mark.parametrize("mode", ["low", "high"])
@pytest.mark.parametrize("stream", [False, True])
def test_beijing_explicit_wire_and_legacy_conflicts(mode, stream):
    caps = {**fixed(mode), "aliyun_deepseek_non_thinking": True}
    pair = route(caps, "openai-compatible", SNAPSHOT, BEIJING)
    validate_profile_policy(*pair)
    pair[0].temperature = 0
    payload = build_request(*pair, TEXT, stream=stream)
    assert payload["enable_thinking"] is True and payload["reasoning_effort"] == mode
    assert {"thinking", "extra_body", "reasoning_mode", "reasoning_modes"}.isdisjoint(payload)
    assert resolve_options(*pair, TEXT, stream=stream) == {
        "enable_thinking": True,
        "reasoning_effort": mode,
    }
    for request in (SELECT, STRICT):
        with pytest.raises(ModelGatewayError):
            resolve_options(*pair, request, stream=stream)


def test_builtin_endpoint_only_for_explicit_flash_modes():
    for mode in ("off", "low", "high"):
        implicit = route(fixed(mode), base=None)
        validate_profile_policy(*implicit)
        assert resolve_options(*implicit, TEXT, stream=False) == resolve_options(
            *route(fixed(mode)), TEXT, stream=False
        )
    for request in (LOW, OFF):
        assert resolve_options(*route({}, base=None), request, stream=True) == {}
