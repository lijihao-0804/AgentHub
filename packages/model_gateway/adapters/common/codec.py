"""OpenAI-compatible message, prompt cache and tool-call codecs."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from packages.core.canonical.json_parse import load_unique_json
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelToolCall,
    ModelToolCallDelta,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile


def _value(source: Any, key: str, default: Any = None) -> Any:
    if isinstance(source, Mapping):
        return source.get(key, default)
    return getattr(source, key, default)


def _message_payload(message: ModelMessage) -> dict[str, Any]:
    payload: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.name is not None:
        payload["name"] = message.name
    if message.role == "tool":
        payload["tool_call_id"] = message.tool_call_id
    if message.tool_calls:
        payload["tool_calls"] = [
            {
                **(
                    {"id": call.provider_tool_call_id}
                    if call.provider_tool_call_id is not None
                    else {}
                ),
                "type": "function",
                "function": {
                    "name": call.name,
                    # JSON object key order is not meaningful to the tool, but
                    # must be stable when a past call is replayed in a prefix.
                    "arguments": call.arguments_json(),
                },
            }
            for call in message.tool_calls
        ]
    return payload


def openai_compatible_model_input(request: ModelRequest) -> dict[str, Any]:
    """Project the messages and local function declarations sent to the provider."""
    payload: dict[str, Any] = {
        "messages": [_message_payload(message) for message in request.messages]
    }
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": json.loads(tool.parameters_json()),
                },
            }
            for tool in request.tools
        ]
    return payload


_EPHEMERAL_CACHE_CONTROL = {"type": "ephemeral"}


def _explicit_prompt_cache_enabled(profile: ModelProfile) -> bool:
    capabilities = profile.capabilities
    if isinstance(capabilities, ModelCapabilities):
        return capabilities.explicit_prompt_cache
    if isinstance(capabilities, Mapping):
        return capabilities.get("explicit_prompt_cache") is True
    return False


def _mark_message_cache_breakpoint(message: dict[str, Any]) -> bool:
    content = message.get("content")
    if isinstance(content, str) and content:
        message["content"] = [
            {
                "type": "text",
                "text": content,
                "cache_control": dict(_EPHEMERAL_CACHE_CONTROL),
            }
        ]
        return True
    if isinstance(content, list) and content:
        last_block = content[-1]
        if isinstance(last_block, dict):
            last_block["cache_control"] = dict(_EPHEMERAL_CACHE_CONTROL)
            return True
    return False


def _apply_explicit_cache_breakpoints(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
) -> None:
    """Attach ephemeral cache_control breakpoints to the stable prefix and prior turn.

    Follows Anthropic / LiteLLM / Qwen explicit prompt-caching conventions:
    1. Last tool definition (caches the frozen tool schema prefix).
    2. Last leading system message (caches the static system prompt prefix).
    3. Penultimate non-system message when >= 2 conversation turns exist
       (caches prior conversation history and tool observations up to the new turn).
    """
    if tools:
        tools[-1]["cache_control"] = dict(_EPHEMERAL_CACHE_CONTROL)

    last_leading_system_idx: int | None = None
    for idx, msg in enumerate(messages):
        if msg.get("role") == "system":
            last_leading_system_idx = idx
        else:
            break
    if last_leading_system_idx is not None:
        _mark_message_cache_breakpoint(messages[last_leading_system_idx])

    non_system_start = 0 if last_leading_system_idx is None else last_leading_system_idx + 1
    if len(messages) - non_system_start >= 2:
        _mark_message_cache_breakpoint(messages[-2])


def _provider_tool_call(name: Any, arguments: Any, call_id: str | None) -> ModelToolCall:
    if (
        not isinstance(name, str)
        or not name.strip()
        or (call_id is not None and not isinstance(call_id, str))
    ):
        raise ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)
    try:
        if isinstance(arguments, str):
            arguments = load_unique_json(arguments)
        if not isinstance(arguments, Mapping):
            raise ValueError
        call = ModelToolCall(name, arguments, call_id)
        # Also reject exponent overflow and lone surrogates before the call
        # can be executed or admitted into a subsequent model request.
        call.arguments_json().encode("utf-8")
        return call
    except (TypeError, ValueError, RecursionError):
        raise ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE) from None


def _normalize_tool_call(tool_call: Any) -> ModelToolCall:
    function = _value(tool_call, "function", {})
    return _provider_tool_call(
        _value(function, "name"), _value(function, "arguments", {}), _value(tool_call, "id")
    )


def _merge_tool_identity(current: str | None, incoming: Any) -> str | None:
    # Continuations may omit or repeat identity, but cannot rebind earlier arguments.
    if incoming is None or incoming == "":
        return current
    if not isinstance(incoming, str) or (current is not None and incoming != current):
        raise ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)
    return incoming


def _stream_events(
    chunk: Any,
    *,
    content_parts: list[str],
    tool_parts: dict[int, dict[str, Any]],
) -> list[ModelStreamEvent]:
    events: list[ModelStreamEvent] = []
    choices = _value(chunk, "choices", []) or []
    for choice in choices:
        delta = _value(choice, "delta", {})
        content = _value(delta, "content") or _value(delta, "refusal")
        if content:
            content_parts.append(content)
            events.append(
                ModelStreamEvent(
                    event_type=ModelStreamEventType.MESSAGE_DELTA,
                    message_delta=content,
                )
            )
        for tool_call in _value(delta, "tool_calls", []) or []:
            index = int(_value(tool_call, "index", 0))
            function = _value(tool_call, "function", {})
            parts = tool_parts.setdefault(
                index,
                {"name": None, "arguments": [], "provider_tool_call_id": None},
            )
            parts["name"] = _merge_tool_identity(parts["name"], _value(function, "name"))
            parts["provider_tool_call_id"] = _merge_tool_identity(
                parts["provider_tool_call_id"], _value(tool_call, "id")
            )
            fragment = _value(function, "arguments")
            if fragment is None:
                fragment = ""
            if not isinstance(fragment, str):
                raise ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)
            parts["arguments"].append(fragment)
            events.append(
                ModelStreamEvent(
                    event_type=ModelStreamEventType.TOOL_CALL_DELTA,
                    tool_call_delta=ModelToolCallDelta(
                        index=index,
                        name=parts["name"],
                        arguments_delta=fragment,
                        provider_tool_call_id=parts["provider_tool_call_id"],
                    ),
                )
            )
    return events


def _stream_finish_reason(chunk: Any) -> str | None:
    choices = _value(chunk, "choices", []) or []
    return _value(choices[0], "finish_reason") if choices else None


def _complete_tool_call(parts: dict[str, Any]) -> ModelToolCall:
    return _provider_tool_call(
        parts["name"], "".join(parts["arguments"]), parts["provider_tool_call_id"]
    )
