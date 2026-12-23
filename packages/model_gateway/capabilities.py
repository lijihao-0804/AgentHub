"""Capability conversion and strict validation for model profiles."""

from collections.abc import Mapping
from typing import Any

from packages.model_gateway.contracts import (
    CapabilityRequirements,
    ModelCapabilities,
    ModelRequest,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode

# Request requirements cannot opt a profile into caching or provider controls.
_REQUEST_CAPABILITIES = (
    "tool_calling",
    "streaming",
    "structured_output",
    "vision",
    "aliyun_deepseek_non_thinking",
)


def capabilities_from_mapping(values: Mapping[str, Any]) -> ModelCapabilities:
    """Convert JSON profile capabilities to the stable internal type."""

    if not isinstance(values, Mapping):
        raise ValueError("capabilities must be a mapping")
    modes = values.get("reasoning_modes", [])
    if type(modes) is not list:
        raise ValueError("reasoning_modes must be a JSON list")
    return ModelCapabilities(
        tool_calling=values.get("tool_calling", False),
        streaming=values.get("streaming", False),
        structured_output=values.get("structured_output", False),
        vision=values.get("vision", False),
        max_context_tokens=values.get("max_context_tokens"),
        context_metadata=values.get("context_metadata"),
        aliyun_deepseek_non_thinking=values.get("aliyun_deepseek_non_thinking", False),
        explicit_prompt_cache=values.get("explicit_prompt_cache", False),
        gateway_adapter=values.get("gateway_adapter"),
        reasoning_mode=values.get("reasoning_mode"),
        reasoning_modes=tuple(modes),
        stream_usage=values.get("stream_usage", True),
        max_output_tokens=values.get("max_output_tokens"),
    )


def validate_capabilities(
    values: ModelCapabilities | Mapping[str, Any],
    required: CapabilityRequirements,
) -> ModelCapabilities:
    """Require every declared capability, including numeric context capacity."""

    capabilities = (
        values if isinstance(values, ModelCapabilities) else capabilities_from_mapping(values)
    )
    # No route currently verifies explicit breakpoints. Keep the declaration
    # readable for historical snapshots, but never turn it into permission.
    if capabilities.explicit_prompt_cache:
        raise ModelGatewayError(ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH)
    for name in required.required:
        if name not in _REQUEST_CAPABILITIES or not getattr(capabilities, name):
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH)
    if required.max_context_tokens is not None:
        available = capabilities.max_context_tokens
        if available is None or available < required.max_context_tokens:
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH)
    return capabilities


def effective_capability_requirements(
    request: ModelRequest,
    mode: str,
) -> CapabilityRequirements:
    """Combine caller requirements with requirements implied by the gateway mode."""

    required = set(request.required_capabilities.required)
    if request.tools:
        required.add("tool_calling")
    if request.response_schema is not None:
        required.add("structured_output")
    if mode == "stream":
        required.add("streaming")
    elif mode != "generate":
        raise ValueError("unsupported model gateway mode")
    return CapabilityRequirements(
        required=frozenset(required),
        max_context_tokens=request.required_capabilities.max_context_tokens,
    )


__all__ = [
    "capabilities_from_mapping",
    "effective_capability_requirements",
    "validate_capabilities",
]
