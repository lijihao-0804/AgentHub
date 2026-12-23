"""Decode provider JSON at the wire boundary, before publishing any model data."""

from typing import Any

from packages.core.canonical.json_parse import load_unique_json
from packages.model_gateway import timing
from packages.model_gateway.adapters.common.codec import _normalize_tool_call
from packages.model_gateway.contracts import ModelResponse
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential

from .usage import estimate_cost, normalize_usage


def bad_response() -> ModelGatewayError:
    return ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)


def decode_object(data: bytes) -> dict[str, Any]:
    try:
        value = load_unique_json(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise bad_response() from None
    if not isinstance(value, dict) or value.get("error") is not None:
        raise bad_response()
    return value


def text(value: Any) -> str | None:
    if value is not None:
        if not isinstance(value, str):
            raise bad_response()
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise bad_response() from None
    return value


def parse_choice(raw: dict, *, stream: bool) -> tuple[dict, str | None]:
    choices = raw.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise bad_response()
    choice = choices[0]
    if not isinstance(choice, dict) or choice.get("error") is not None:
        raise bad_response()
    index = choice.get("index", 0)
    if type(index) is not int or index != 0:
        raise bad_response()
    reason = text(choice.get("finish_reason"))
    if reason is not None and (not reason.strip() or reason == "error"):
        raise bad_response()
    message = choice.get("delta" if stream else "message")
    if stream and message is None and reason:
        message = {}
    if not isinstance(message, dict) or message.get("error") is not None:
        raise bad_response()
    if text(message.get("reasoning_content")):
        timing.mark("first_reasoning_ms")
    if text(message.get("content")):
        timing.mark("first_content_ms")
    text(message.get("refusal"))
    calls = message.get("tool_calls")
    if calls is not None:
        if not isinstance(calls, list):
            raise bad_response()
        for call in calls:
            if not isinstance(call, dict) or call.get("type", "function") != "function":
                raise bad_response()
            text(call.get("id"))
            if stream:
                index = call.get("index", 0)
                if type(index) is not int or index < 0:
                    raise bad_response()
            function = call.get("function", {})
            if not isinstance(function, dict):
                raise bad_response()
            text(function.get("name"))
            if stream:
                text(function.get("arguments"))
            elif "arguments" not in function:
                raise bad_response()
    return message, reason


def is_refusal(message: dict, reason: str | None) -> bool:
    return bool(message.get("refusal")) or (reason or "").strip().lower() in {
        "content_filter",
        "refusal",
    }


def parse_response(
    data: bytes, profile: ModelProfile, credential: ProviderCredential
) -> ModelResponse:
    raw = decode_object(data)
    message, reason = parse_choice(raw, stream=False)
    if message.get("tool_calls") and is_refusal(message, reason):
        raise bad_response()
    calls = tuple(_normalize_tool_call(call) for call in message.get("tool_calls") or ())
    if reason == "tool_calls" and not calls:
        raise bad_response()
    usage = normalize_usage(raw.get("usage"))
    return ModelResponse(
        content=message.get("content") or message.get("refusal") or "",
        tool_calls=calls,
        provider=credential.provider,
        model=profile.model,
        finish_reason=reason,
        usage=usage,
        cost_estimate=estimate_cost(profile, credential, usage) if usage is not None else None,
        provider_response_id=text(raw.get("id")),
    )
