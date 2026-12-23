"""Build the JSON body of one Chat Completions attempt."""

from typing import Any

from packages.model_gateway import provider_policy
from packages.model_gateway.adapters.common.codec import (
    _apply_explicit_cache_breakpoints,
    _explicit_prompt_cache_enabled,
    _value,
    openai_compatible_model_input,
)
from packages.model_gateway.contracts import ModelRequest
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential


def build_request(
    profile: ModelProfile,
    credential: ProviderCredential,
    request: ModelRequest,
    *,
    stream: bool,
) -> dict[str, Any]:
    """Strip only the matching router prefix, preserving namespaced upstream IDs."""
    provider = credential.provider.strip().lower().replace("_", "-")
    if provider == "deepseek":
        model = profile.model.removeprefix("deepseek/")
    elif provider in {"openai", "openai-compatible"}:
        model = profile.model.removeprefix("openai/")
    else:
        raise ModelGatewayError(ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE)

    options = provider_policy.resolve_options(profile, credential, request, stream=stream)
    body = {
        "model": model,
        **openai_compatible_model_input(request),
        **provider_policy.sampling_options(profile, credential, options),
        **options,
        "stream": stream,
    }
    if stream and _value(profile.capabilities, "stream_usage", True):
        body["stream_options"] = {"include_usage": True}

    if _explicit_prompt_cache_enabled(profile):
        _apply_explicit_cache_breakpoints(body["messages"], body.get("tools"))
    schema = request.response_schema
    if schema is not None:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema.name,
                "schema": dict(schema.json_schema),
                "strict": schema.strict,
            },
        }
    return body
