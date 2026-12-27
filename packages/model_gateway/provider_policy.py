"""Closed reasoning options shared by the native and LiteLLM transports."""

from collections.abc import Mapping
from typing import Any

from packages.model_gateway.capabilities import capabilities_from_mapping
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelCapabilities,
    ModelRequest,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.provider_modes import (
    aliyun_options,
    beijing_modes,
    flash_modes,
    flash_text_options,
    openai_modes,
)

_POLICY_FIELDS = frozenset(
    {
        "gateway_adapter",
        "reasoning_mode",
        "reasoning_modes",
        "max_output_tokens",
        "stream_usage",
        "context_metadata",
        "max_context_tokens",
    }
)


def _mismatch() -> ModelGatewayError:
    return ModelGatewayError(ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH)


def _capabilities(profile: ModelProfile) -> ModelCapabilities:
    caps = profile.capabilities
    if isinstance(caps, ModelCapabilities):
        return caps
    try:
        return capabilities_from_mapping(caps)
    except (TypeError, ValueError):
        raise _mismatch() from None


def effective_mode(options: dict[str, Any]) -> str:
    """Label only the final wire fields, not the provider's internal compute."""
    thinking = options.get("thinking")
    effort = options.get("reasoning_effort")
    if (
        options.get("enable_thinking") is False
        or (isinstance(thinking, Mapping) and thinking.get("type") == "disabled")
        or effort == "none"
    ):
        return "off"
    return effort if effort in ("low", "high") else "default"


def _declared_options(
    profile: ModelProfile, credential: ProviderCredential, caps: ModelCapabilities
) -> dict[str, dict[str, Any]]:
    limits = [caps.max_output_tokens, caps.max_context_tokens]
    if caps.context_metadata is not None:
        limits.append(caps.context_metadata.max_output_tokens)
    if type(profile.max_tokens) is not int or profile.max_tokens <= 0:
        raise _mismatch()
    if any(limit is not None and profile.max_tokens > limit for limit in limits):
        raise _mismatch()
    if not caps.reasoning_modes:
        return {}

    if not isinstance(credential.provider, str) or not isinstance(profile.model, str):
        raise _mismatch()
    if credential.base_url is not None and not isinstance(credential.base_url, str):
        raise _mismatch()
    provider = credential.provider.strip().lower().replace("_", "-")
    if provider == "deepseek":
        options = flash_modes(profile.model.removeprefix("deepseek/"), credential.base_url)
    elif provider == "openai":
        options = openai_modes(profile.model.removeprefix("openai/"), credential.base_url)
    elif provider == "openai-compatible":
        options = beijing_modes(profile.model, credential.base_url)
    else:
        raise _mismatch()

    # Reject even unused unsupported declarations before publishing a snapshot.
    if any(mode not in options for mode in caps.reasoning_modes):
        raise _mismatch()
    return {mode: options[mode] for mode in caps.reasoning_modes}


def _auto_options(request: ModelRequest, declared: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if (
        request.tools
        or request.response_schema is not None
        or request.required_capabilities.required.intersection(
            {"tool_calling", "structured_output"}
        )
        or any(message.role == "tool" or message.tool_calls for message in request.messages)
    ):
        return {}
    # Classify the supplied goal without budgeting for solving it. Only use a
    # mode explicitly declared and validated for this route.
    if request.intent_classification and "off" in declared and not request.preserve_high_effort:
        return declared["off"]
    from packages.model_gateway.effort import choose_effort

    choice = choose_effort(request)
    if choice == "high" and choice not in declared:
        # Do not turn a high request into a lower effort on a fallback route.
        raise _mismatch()
    return declared.get(choice, {})


def sampling_options(
    profile: ModelProfile, credential: ProviderCredential, options: Mapping[str, Any]
) -> dict[str, Any]:
    """Preflight the requested temperature against the resolved, official route."""
    modes = (
        openai_modes(profile.model.removeprefix("openai/"), credential.base_url)
        if credential.provider.strip().lower() == "openai"
        else {}
    )
    if not modes:
        return {"max_tokens": profile.max_tokens, "temperature": float(profile.temperature)}

    # An explicit, supported off mode permits sampling. Never infer it from
    # a model's default, or round a non-default Decimal to 1 before checking.
    result = {"max_completion_tokens": profile.max_tokens}
    if "off" in modes and options.get("reasoning_effort") == modes["off"]["reasoning_effort"]:
        result["temperature"] = float(profile.temperature)
    elif isinstance(profile.temperature, bool) or profile.temperature != 1:
        raise ModelGatewayError(ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH)
    return result


def validate_profile_policy(profile: ModelProfile, credential: ProviderCredential) -> None:
    """Check a profile against its own route before publication or dispatch."""
    caps = _capabilities(profile)
    declared = _declared_options(profile, credential, caps)
    options = declared.get(caps.reasoning_mode, {})
    if credential.provider.strip().lower() == "openai" and openai_modes(
        profile.model.removeprefix("openai/"), credential.base_url
    ):
        sampling_options(profile, credential, options)


def resolve_options(
    profile: ModelProfile,
    credential: ProviderCredential,
    request: ModelRequest,
    *,
    stream: bool,
) -> dict[str, Any]:
    """Return only provider JSON options. Re-evaluate the route on each fallback."""
    # Old direct adapter calls can have partial mappings with no policy fields.
    # In particular, only literal True opts into the legacy Aliyun selector.
    caps = getattr(profile, "capabilities", None)
    legacy_only = caps is None or (isinstance(caps, Mapping) and _POLICY_FIELDS.isdisjoint(caps))
    mode = None
    declared = {}
    if not legacy_only:
        caps = _capabilities(profile)
        mode = caps.reasoning_mode
        declared = _declared_options(profile, credential, caps)
    fixed = declared.get(mode, {})
    legacy: dict[str, Any] = {}
    if request.request_mode is not AliyunDeepSeekRequestMode.PROVIDER_DEFAULT:
        provider = credential.provider.strip().lower().replace("_", "-")
        legacy = aliyun_options(profile, provider, credential.base_url, request.request_mode)
    elif mode == "auto":
        return _auto_options(request, declared)
    elif stream and credential.provider == "deepseek":
        legacy = flash_text_options(
            profile.model.removeprefix("deepseek/"), credential.base_url, request
        )
    if fixed and legacy and fixed != legacy:
        raise _mismatch()
    return fixed or legacy
