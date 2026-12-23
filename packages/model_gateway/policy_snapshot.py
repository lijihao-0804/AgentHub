"""Deterministic, non-secret projections of published gateway policies.

Compare signatures only when both snapshots are comparable. A signature identifies
the projected policy, not a deployment, a bill, or the contents of a request.
"""

from decimal import Decimal
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.contracts import (
    ProviderEgress,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)
from packages.model_gateway.egress import ProviderEgressError, effective_provider_base_url

GATEWAY_POLICY_VERSION = "gateway_policy_v1"


def _decimal(value: Decimal) -> str:
    # Decimal.normalize() rounds to the caller's ambient precision.
    text = format(value, "f")
    if not value:
        return "0"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _identifier(value: str) -> str:
    # An imported routing label can itself contain a URL or userinfo. Preserve
    # its contribution to identity without returning that text to evaluators.
    if any(marker in value for marker in ("//", "@", "?", "#", "\\")) or any(
        char.isspace() for char in value
    ):
        return "sha256:" + canonical_json_hash({"identifier": value})
    return value


def _profile(
    profile: ResolvedModelExecutionProfile, path: str, reasons: list[str]
) -> dict[str, Any]:
    caps = profile.capabilities
    adapter = caps.gateway_adapter
    mode = caps.reasoning_mode
    if adapter is None:
        reasons.append(f"{path}.gateway_adapter_not_frozen")
    if mode is None:
        reasons.append(f"{path}.reasoning_mode_not_frozen")

    egress = profile.provider_egress
    endpoint_hash = None
    egress_version = None
    if not isinstance(egress, ProviderEgress):
        reasons.append(f"{path}.provider_egress_not_frozen")
    else:
        egress_version = egress.policy_version
        try:
            # Only a versioned null base URL means the builtin destination.
            url = effective_provider_base_url(profile.provider, egress.base_url)
        except ProviderEgressError:
            reasons.append(f"{path}.endpoint_unresolved")
        else:
            endpoint_hash = canonical_json_hash({"policy_version": egress_version, "url": url})

    # An old plan deserialized today may inherit stream_usage=True from the
    # dataclass. It is not historical evidence of a usage request.
    incomplete = adapter is None or mode is None
    metadata = caps.context_metadata
    return {
        "provider": _identifier(profile.provider),
        "model": _identifier(profile.model),
        "provider_egress_version": egress_version,
        "endpoint_hash": endpoint_hash,
        "gateway_adapter": adapter,
        "temperature": _decimal(profile.temperature),
        "max_tokens": profile.max_tokens,
        "max_context_tokens": caps.max_context_tokens,
        "max_output_tokens": caps.max_output_tokens,
        "context_limits": {
            key: metadata.get(key)
            for key in (
                "max_input_tokens",
                "max_output_tokens",
                "deployment_input_limit",
                "input_output_semantics",
                "output_reserve_semantics",
            )
        }
        if metadata is not None
        else None,
        "timeout_seconds": _decimal(profile.timeout_seconds),
        "reasoning_mode": mode,
        "reasoning_modes": None
        if incomplete and not caps.reasoning_modes
        else sorted(caps.reasoning_modes),
        "aliyun_deepseek_non_thinking": caps.aliyun_deepseek_non_thinking,
        "streaming": caps.streaming,
        "stream_usage": None if incomplete and caps.stream_usage else caps.stream_usage,
        "explicit_prompt_cache": caps.explicit_prompt_cache,
        "tool_calling": caps.tool_calling,
        "structured_output": caps.structured_output,
        "vision": caps.vision,
    }


def gateway_snapshot(plan: ResolvedModelExecutionPlan) -> dict[str, Any]:
    """Project only frozen policy fields, keeping fallback order significant."""
    reasons: list[str] = []
    snapshot = {
        "schema_version": 1,
        "policy_version": GATEWAY_POLICY_VERSION,
        "retry_policy": {"max_attempts": plan.retry_policy.max_attempts},
        "primary": _profile(plan.primary, "primary", reasons),
        "fallbacks": [
            _profile(profile, f"fallbacks[{index}]", reasons)
            for index, profile in enumerate(plan.fallbacks)
        ],
        "comparable": not reasons,
        "reasons": reasons,
    }
    return {**snapshot, "signature": canonical_json_hash(snapshot)}
