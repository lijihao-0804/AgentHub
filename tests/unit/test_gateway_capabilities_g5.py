"""Offline checks for server-owned model controls and legacy snapshot defaults."""

import json
from dataclasses import asdict

import pytest

from packages.model_gateway.capabilities import (
    capabilities_from_mapping,
    validate_capabilities,
)
from packages.model_gateway.contracts import CapabilityRequirements, ModelCapabilities
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode


def test_historical_snapshot_defaults_and_unrecognized_controls():
    old = capabilities_from_mapping(
        {"streaming": True, "request_mode": "off", "extra_body": {"thinking": True}}
    )
    assert old == ModelCapabilities(streaming=True)
    assert old.stream_usage and not old.explicit_prompt_cache
    assert old.gateway_adapter is old.reasoning_mode is old.max_output_tokens is None
    assert old.reasoning_modes == ()
    validate_capabilities(old, CapabilityRequirements())


@pytest.mark.parametrize("adapter", ["native", "litellm"])
@pytest.mark.parametrize("mode", [None, "default", "auto", "off", "low", "high"])
def test_profile_and_json_snapshot_round_trip(adapter, mode):
    modes = ["high", "off", "low"]
    caps = capabilities_from_mapping(
        {
            "gateway_adapter": adapter,
            "reasoning_modes": modes,
            "reasoning_mode": mode,
            "stream_usage": False,
            "max_output_tokens": 512,
            "explicit_prompt_cache": True,
            "aliyun_deepseek_non_thinking": True,
        }
    )
    modes.clear()
    assert caps.reasoning_modes == ("high", "off", "low")
    assert caps.gateway_adapter == adapter and caps.reasoning_mode == mode
    assert not caps.stream_usage and caps.max_output_tokens == 512
    assert caps.explicit_prompt_cache and caps.aliyun_deepseek_non_thinking
    snapshot = json.loads(json.dumps(asdict(caps)))
    assert capabilities_from_mapping(snapshot) == ModelCapabilities(**snapshot) == caps


@pytest.mark.parametrize(
    "values",
    [
        {"gateway_adapter": "Native"},
        {"gateway_adapter": []},
        {"reasoning_mode": "low"},
        {"reasoning_mode": "off", "reasoning_modes": ["high"]},
        {"reasoning_mode": "medium", "reasoning_modes": ["low"]},
        {"reasoning_mode": True},
        {"reasoning_modes": ["off", "off"]},
        {"reasoning_modes": ["auto"]},
        {"reasoning_modes": ["default"]},
        {"reasoning_modes": [[]]},
        {"reasoning_modes": None},
        {"reasoning_modes": "low"},
        {"stream_usage": None},
        {"stream_usage": 1},
        {"explicit_prompt_cache": "true"},
        {"explicit_prompt_cache": 1},
        {"streaming": 0},
        {"max_output_tokens": True},
        {"max_output_tokens": 1.0},
        {"max_output_tokens": 0},
        {"max_output_tokens": -1},
        {"max_output_tokens": 32, "max_context_tokens": 16},
    ],
)
def test_invalid_declarations_fail_in_both_paths(values):
    with pytest.raises(ValueError):
        capabilities_from_mapping(values)
    with pytest.raises(ValueError):
        ModelCapabilities(**values)


def test_mapping_requires_json_list_and_default_modes_need_no_fixed_support():
    with pytest.raises(ValueError):
        capabilities_from_mapping({"reasoning_modes": ("low",)})
    for mode in ("default", "auto"):
        validate_capabilities({"reasoning_mode": mode}, CapabilityRequirements())


@pytest.mark.parametrize(
    "control",
    [
        "explicit_prompt_cache",
        "stream_usage",
        "gateway_adapter",
        "reasoning_mode",
        "reasoning_modes",
        "max_output_tokens",
    ],
)
def test_control_is_not_a_request_capability(control):
    caps = ModelCapabilities(
        gateway_adapter="native",
        reasoning_mode="off",
        reasoning_modes=("off",),
        max_output_tokens=128,
    )
    with pytest.raises(ModelGatewayError) as exc:
        validate_capabilities(caps, CapabilityRequirements(required=frozenset({control})))
    assert exc.value.code == ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH


@pytest.mark.parametrize("typed", [False, True])
def test_unverified_cache_is_readable_but_not_admitted(typed):
    raw = {"explicit_prompt_cache": True}
    caps = capabilities_from_mapping(raw)
    assert caps.explicit_prompt_cache
    with pytest.raises(ModelGatewayError) as exc:
        validate_capabilities(caps if typed else raw, CapabilityRequirements())
    assert exc.value.code == ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH
