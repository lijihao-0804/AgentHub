"""Build the JSON body of one Chat Completions attempt."""

from typing import Any

from packages.model_gateway.adapters.common.codec import (
    _apply_explicit_cache_breakpoints,
    _explicit_prompt_cache_enabled,
    openai_compatible_model_input,
)
from packages.model_gateway.adapters.openai_compatible.providers.aliyun import (
    aliyun_options,
)
from packages.model_gateway.adapters.openai_compatible.providers.deepseek import (
    flash_text_options,
)
from packages.model_gateway.contracts import AliyunDeepSeekRequestMode, ModelRequest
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

    body = {
        "model": model,
        **openai_compatible_model_input(request),
        "temperature": float(profile.temperature),
        "max_tokens": profile.max_tokens,
        "stream": stream,
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    if request.request_mode is not AliyunDeepSeekRequestMode.PROVIDER_DEFAULT:
        body.update(aliyun_options(profile, provider, credential.base_url, request.request_mode))
    elif stream and credential.provider == "deepseek":
        body.update(flash_text_options(model, credential.base_url, request))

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
