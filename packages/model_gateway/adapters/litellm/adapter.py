"""Single-attempt LiteLLM adapter with AgentHub-native normalization."""

from __future__ import annotations

import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urlsplit

from packages.core.canonical.json_parse import load_unique_json
from packages.core.config.settings import get_settings
from packages.model_gateway.adapters.litellm.provider_http import (
    TransportFactory,
    guarded_sdk_client,
)
from packages.model_gateway.cache_capability import PromptCacheCapability, prompt_cache_capability
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    CostEstimate,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelToolCall,
    ModelToolCallDelta,
    ModelUsage,
)
from packages.model_gateway.egress import ProviderEgressError, ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError

logger = logging.getLogger(__name__)

_MISSING = object()
_ALIYUN_BEIJING_HOST_SUFFIX = ".cn-beijing.maas.aliyuncs.com"
_ALIYUN_BEIJING_OPENAI_PATH = "/compatible-mode/v1"
_ALIYUN_DEEPSEEK_NON_THINKING_SNAPSHOTS = frozenset(
    {
        "deepseek-v4.1-flash-1017",
        "deepseek-v4.1-flash-1214",
    }
)


class LiteLLMClient(Protocol):
    def acompletion(self, **kwargs: Any) -> Any: ...


def _default_client() -> LiteLLMClient:
    import litellm

    return litellm


def _value(source: Any, key: str, default: Any = None) -> Any:
    if isinstance(source, Mapping):
        return source.get(key, default)
    return getattr(source, key, default)


def _provider_model(credential: ProviderCredential, model: str) -> str:
    provider = credential.provider.strip().lower().replace("_", "-")
    if provider == "deepseek":
        return model if model.startswith("deepseek/") else f"deepseek/{model}"
    if provider in {"openai-compatible", "openai"}:
        return model if model.startswith("openai/") else f"openai/{model}"
    raise ModelGatewayError(ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE)


def _is_verified_aliyun_beijing_openai_endpoint(base_url: str | None) -> bool:
    if not base_url:
        return False
    try:
        parsed = urlsplit(base_url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and hostname is not None
        and hostname.endswith(_ALIYUN_BEIJING_HOST_SUFFIX)
        and len(hostname) > len(_ALIYUN_BEIJING_HOST_SUFFIX)
        and port is None
        and parsed.username is None
        and parsed.password is None
        and parsed.path.rstrip("/") == _ALIYUN_BEIJING_OPENAI_PATH
        and not parsed.query
        and not parsed.fragment
    )


def _aliyun_deepseek_request_options(
    profile: ModelProfile,
    credential: ProviderCredential,
    mode: AliyunDeepSeekRequestMode,
) -> dict[str, Any]:
    if mode is AliyunDeepSeekRequestMode.PROVIDER_DEFAULT:
        return {}
    provider = credential.provider.strip().lower().replace("_", "-")
    if mode is AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING:
        capabilities = profile.capabilities
        opted_in = (
            capabilities.aliyun_deepseek_non_thinking
            if isinstance(capabilities, ModelCapabilities)
            else isinstance(capabilities, Mapping)
            and capabilities.get("aliyun_deepseek_non_thinking") is True
        )
        if (
            provider != "openai-compatible"
            or (
                profile.model != "deepseek-v4.1-flash"
                and profile.model not in _ALIYUN_DEEPSEEK_NON_THINKING_SNAPSHOTS
            )
            or not credential.base_url
            or not opted_in
        ):
            return {}
    elif (
        mode is not AliyunDeepSeekRequestMode.NON_THINKING
        or provider != "openai-compatible"
        or profile.model not in _ALIYUN_DEEPSEEK_NON_THINKING_SNAPSHOTS
        or not _is_verified_aliyun_beijing_openai_endpoint(credential.base_url)
    ):
        raise ModelGatewayError(ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH)
    # Alibaba Cloud's OpenAI-compatible API takes enable_thinking at the top level.
    # LiteLLM passes extra_body through to the SDK, which merges it into the body.
    # https://docs.modelstudio.console.alibabacloud.com/en/model-studio/qwen-api-via-openai-chat-completions
    return {"extra_body": {"enable_thinking": False}}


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


def _request_payload(
    profile: ModelProfile,
    credential: ProviderCredential,
    request: ModelRequest,
    *,
    stream: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": _provider_model(credential, profile.model),
        **openai_compatible_model_input(request),
        "temperature": float(profile.temperature),
        "max_tokens": profile.max_tokens,
        "timeout": float(profile.timeout_seconds),
        "num_retries": 0,
        "api_key": credential.secret,
        "stream": stream,
    }
    payload.update(_aliyun_deepseek_request_options(profile, credential, request.request_mode))
    if stream:
        # OpenAI-compatible providers omit usage from a stream unless it is asked
        # for, and both providers this adapter speaks to are OpenAI-compatible.
        # Without it a streamed run reports no tokens and no cost, which leaves
        # the per-run cost ceiling with nothing to measure -- it would pass every
        # check while reading as a guarantee.
        payload["stream_options"] = {"include_usage": True}
        # Recheck the actual route on each attempt, including fallbacks. An
        # implicit SDK endpoint or a compatible proxy isn't an opt-in target.
        if (
            (request.prefer_immediate_text is True or request.prefer_balanced_text is True)
            and request.request_mode is AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
            and credential.provider == "deepseek"
            and payload["model"] == "deepseek/deepseek-flash"
            and credential.base_url in ("https://api.deepseek.com", "https://api.deepseek.com/v1")
            and not request.tools
            and request.response_schema is None
            and request.required_capabilities.required.isdisjoint(
                ("tool_calling", "structured_output")
            )
            and all(m.role != "tool" and not m.tool_calls for m in request.messages)
        ):
            if request.prefer_immediate_text:
                payload["thinking"] = {"type": "disabled"}
            else:
                # LiteLLM's DeepSeek mapper collapses low into thinking=enabled.
                # Pass the effort through unchanged and leave thinking at its default.
                payload["extra_body"] = {"reasoning_effort": "low"}
    if credential.base_url:
        payload["api_base"] = credential.base_url
    if _explicit_prompt_cache_enabled(profile):
        _apply_explicit_cache_breakpoints(payload["messages"], payload.get("tools"))
    if request.response_schema is not None:
        schema = request.response_schema
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema.name,
                "schema": dict(schema.json_schema),
                "strict": schema.strict,
            },
        }
    return payload


_CONTEXT_CODES = frozenset(
    {
        "context_length_exceeded",
        "context_window_exceeded",
        "prompt_too_long",
        "input_too_long",
        "input_length_exceeded",
    }
)
_CONTEXT_MESSAGE = re.compile(
    r"\b(?:(?:context_length_exceeded|context_window_exceeded|prompt_too_long)\b"
    r"|maximum context length (?:is [0-9]|exceeded)"
    r"|(?:exceeds?|exceeded) (?:the |this )?(?:model['’]s )?(?:maximum )?"
    r"context (?:window|length|limit)"
    r"|(?:prompt|input) (?:is )?too long\b"
    r"|context (?:window|length|limit) (?:has been |is )?exceeded"
    r"|(?:prompt|input) length exceeds"
    r"|(?:input|prompt|request|messages?) (?:tokens? )?exceeds? (?:the )?"
    r"(?:maximum (?:number of )?(?:tokens|context length)|(?:model's )?context window)"
    r"|input token count .{0,64}exceeds the maximum number of tokens)",
    re.IGNORECASE,
)


def _explicit_context_overflow(error: Exception, response: Any, message: str) -> bool:
    """Inspect only SDK error fields, never a request, URL or arbitrary body dump."""
    if type(error).__name__ == "ContextWindowExceededError":
        return True
    body = _value(error, "body")
    if body is None and isinstance(response, Mapping):
        body = response
    if body is None and callable(getattr(response, "json", None)):
        try:
            body = response.json()
        except Exception:
            # HTTP error responses can be non-JSON or unread streamed bodies.
            body = None
    for source in (error, _value(error, "error"), body, _value(body, "error")):
        for field in ("code", "type"):
            code = _value(source, field)
            if isinstance(code, str) and code.strip().lower() in _CONTEXT_CODES:
                return True
        detail = _value(source, "message")
        if isinstance(detail, str) and _CONTEXT_MESSAGE.search(detail[:8192]):
            return True
    # SDK stringification may include debug information after the message.
    return bool(_CONTEXT_MESSAGE.search(message[:8192].split("litellm_debug_info", 1)[0]))


def _normalize_error(error: Exception) -> ModelGatewayError:
    error_name = type(error).__name__.lower()
    response = _value(error, "response")
    status_code = _value(error, "status_code") or _value(response, "status_code")
    try:
        status_number = int(status_code) if status_code is not None else None
    except (TypeError, ValueError, OverflowError):
        status_number = None
    retry_after_seconds = _retry_after_seconds(error)
    if "timeout" in error_name:
        return ModelGatewayError(
            ModelGatewayErrorCode.MODEL_TIMEOUT,
            retryable=True,
            retry_after_seconds=retry_after_seconds,
        )
    if status_number == 429 or "ratelimit" in error_name or "rate_limit" in error_name:
        return ModelGatewayError(
            ModelGatewayErrorCode.MODEL_RATE_LIMITED,
            retryable=True,
            retry_after_seconds=retry_after_seconds,
        )
    if status_number in {401, 403} or "auth" in error_name:
        return ModelGatewayError(ModelGatewayErrorCode.MODEL_AUTH_FAILED)
    try:
        error_msg = str(error)[:8192].lower()
    except Exception:
        error_msg = ""
    if status_number == 400 and _explicit_context_overflow(error, response, error_msg):
        return ModelGatewayError(ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED)
    if status_number in {400, 422} and any(
        marker in error_msg
        for marker in ("response_format", "structured_output", "json_schema", "unavailable now")
    ):
        return ModelGatewayError(
            ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH,
            message="The model provider does not support the requested response_format.",
        )
    if status_number is not None and status_number >= 500:
        return ModelGatewayError(
            ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE,
            retryable=True,
            retry_after_seconds=retry_after_seconds,
        )
    if any(marker in error_name for marker in ("connection", "unavailable", "service")):
        return ModelGatewayError(
            ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE,
            retryable=True,
            retry_after_seconds=retry_after_seconds,
        )
    return ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)


def _retry_after_seconds(error: Any) -> float | None:
    """Read a sanitized Retry-After value from common SDK error shapes."""

    for candidate in (error, _value(error, "response")):
        headers = _value(candidate, "headers")
        if not isinstance(headers, Mapping):
            continue
        raw = next(
            (value for key, value in headers.items() if str(key).lower() == "retry-after"),
            None,
        )
        if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
            continue
        if isinstance(raw, str) and len(raw) > 128:
            continue
        try:
            value = float(raw)
        except OverflowError:
            continue
        except (TypeError, ValueError):
            try:
                retry_at = datetime.strptime(str(raw).strip(), "%a, %d %b %Y %H:%M:%S GMT").replace(
                    tzinfo=UTC
                )
            except ValueError:
                continue
            value = (retry_at - datetime.now(UTC)).total_seconds()
        if value >= 0:
            return value
    return None


def _token_count(value: Any) -> int | None:
    if type(value) is not int or value < 0:
        return None
    return value


def _normalize_usage(value: Any) -> ModelUsage | None:
    if value is None:
        return None
    input_tokens = _token_count(_value(value, "prompt_tokens"))
    output_tokens = _token_count(_value(value, "completion_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    reported_total = _value(value, "total_tokens")
    if reported_total is not None and _token_count(reported_total) != input_tokens + output_tokens:
        # Contradictory provider usage is not evidence of a complete bill.
        return None
    details = _value(value, "prompt_tokens_details")
    cached_tokens = _token_count(_value(details, "cached_tokens"))
    if cached_tokens is None:
        cached_tokens = _token_count(_value(value, "cache_read_input_tokens"))
    if cached_tokens is not None and cached_tokens > input_tokens:
        cached_tokens = None
    return ModelUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        cached_tokens=cached_tokens,
    )


def _normalize_cost(response: Any) -> CostEstimate | None:
    cost = _value(response, "response_cost")
    if cost is None:
        hidden = _value(response, "_hidden_params", {})
        cost = _value(hidden, "response_cost")
    if cost is None:
        return None
    try:
        return CostEstimate(amount=Decimal(str(cost)), currency="USD")
    except (ArithmeticError, ValueError):
        return None


def _cost_from_usage(model: str, usage: ModelUsage | None) -> CostEstimate | None:
    """Price a streamed response from its token counts, or leave it unpriced.

    An unpriced response is a legitimate outcome -- a model the client has no
    price for -- and callers that care (the cost ceiling) already treat it as
    unmeasurable rather than free, so guessing here would be worse than
    returning nothing.
    """

    if usage is None:
        return None
    try:
        from litellm import cost_per_token

        prompt_cost, completion_cost = cost_per_token(
            model=model,
            prompt_tokens=int(usage.input_tokens),
            completion_tokens=int(usage.output_tokens),
        )
        return CostEstimate(
            amount=Decimal(str(prompt_cost)) + Decimal(str(completion_cost)),
            currency="USD",
            is_estimate=True,
        )
    except Exception:
        return None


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


def _normalize_response(
    response: Any,
    *,
    provider: str,
    model: str,
    wire_usage: ModelUsage | None | object = _MISSING,
) -> ModelResponse:
    choices = _value(response, "choices", [])
    if not choices:
        raise ModelGatewayError(ModelGatewayErrorCode.MODEL_BAD_RESPONSE)
    choice = choices[0]
    message = _value(choice, "message", {})
    tool_calls = tuple(
        _normalize_tool_call(tool_call) for tool_call in (_value(message, "tool_calls", []) or [])
    )
    raw_usage = _value(response, "usage")
    usage = _normalize_usage(raw_usage)
    cost = _normalize_cost(response) if raw_usage is None or usage is not None else None
    if wire_usage is not _MISSING:
        # LiteLLM defaults absent counts to zero, including a zero price.
        # Keep SDK pricing only when it is based on the reported counts.
        if wire_usage is None or usage != wire_usage:
            cost = None
        usage = wire_usage if isinstance(wire_usage, ModelUsage) else None
    response_id = _value(response, "id")
    return ModelResponse(
        content=_value(message, "content", "") or _value(message, "refusal", "") or "",
        provider=provider,
        model=model,
        tool_calls=tool_calls,
        finish_reason=_value(choice, "finish_reason"),
        usage=usage,
        cost_estimate=cost,
        provider_response_id=response_id if isinstance(response_id, str) else None,
    )


async def _await_if_needed(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class _StreamEnd:
    """Observe provider SSE before OpenAI consumes [DONE] and LiteLLM adds stop.

    LiteLLM 1.101 also synthesizes usage on iterator exhaustion. Once we see
    HTTP, only decoded wire events can establish completion. Never retain the
    stream, and skip oversized events through their terminating blank line.
    """

    _LIMIT = 256 * 1024

    def __init__(self):
        self.http = False
        self.done = False
        self.reason = False
        self.final_usage = False
        self.reported_usage: ModelUsage | None = None
        self.quoted_markers = 0
        self._line = bytearray()
        self._data = bytearray()
        self._overflow = False
        self._cr = False

    async def observe(self, response):
        self.http = True
        if not response.is_success:
            return  # Leave provider error bodies untouched for SDK error handling.
        decoded = response.aiter_bytes

        async def tapped(*args, **kwargs):
            async for block in decoded(*args, **kwargs):
                previous_cr = self._cr
                self.feed(block)
                # The OpenAI SDK only recognizes a subset of SSE blank-line
                # combinations. Normalize for the SDK after observing the wire.
                # Emit CR immediately, suppressing only its optional paired LF.
                if previous_cr and block.startswith(b"\n"):
                    block = block[1:]
                if b"\r" in block:
                    block = block.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                if block:
                    yield block

        # Both guarded clients consume HTTPX's decoded bytes (including
        # aiter_lines via aiter_text). Leave compression and closing to HTTPX.
        response.aiter_bytes = tapped
        lines = response.aiter_lines

        async def sdk_lines():
            # LiteLLM 1.101's DeepSeek BaseModelResponseIterator checks for
            # "[DONE]" anywhere in a line before returning the parsed JSON.
            # Escape the bracket inside JSON so text/tool deltas survive.
            async for line in lines():
                if "[DONE]" in line and line not in ("data: [DONE]", "data:[DONE]"):
                    line = line.replace("[DONE]", r"\u005bDONE]")
                yield line

        response.aiter_lines = sdk_lines

    def feed(self, block: bytes) -> None:
        start = 0
        for match in re.finditer(rb"[\r\n]", block):
            end = match.start()
            if not (self._cr and start == end and block[end] == 10):
                self._append(block, start, end)
                self._end_line()
            self._cr = block[end] == 13
            start = end + 1
        if start < len(block):
            self._cr = False
            self._append(block, start, len(block))

    def _append(self, block, start, end):
        if start == end:
            return
        if self._overflow or len(self._line) + len(self._data) + end - start > self._LIMIT:
            self._overflow = True
            self._line[:] = b"x"  # A discarded line is not an event boundary.
        else:
            self._line.extend(block[start:end])

    def _end_line(self):
        if self._line:
            if not self._overflow and self._line.startswith(b"data:"):
                self._data.extend(self._line[5:].removeprefix(b" "))
                self._data.append(10)
            self._line.clear()
            return
        if self._data and not self._overflow:
            if self._data == b"[DONE]\n":
                self.done = True
            else:
                try:
                    chunk = json.loads(self._data)
                except (ValueError, RecursionError):
                    pass  # Leave provider decoding errors to the SDK.
                else:
                    if isinstance(chunk, dict) and isinstance(chunk.get("choices"), list):
                        self.record(chunk)
        self._data.clear()
        self._overflow = False

    def record(self, chunk):
        raw_usage = _value(chunk, "usage")
        if raw_usage is not None:
            self.reported_usage = _normalize_usage(raw_usage)
            self.final_usage = False
        choices = _value(chunk, "choices")
        if choices:
            reason = _stream_finish_reason(chunk)
            if isinstance(reason, str) and reason.strip():
                self.reason = True
            elif any(_value(choice, "delta") for choice in choices):
                # Later content invalidates an earlier trailer. A metadata-only
                # chunk need not repeat a previously supplied finish reason.
                self.reason = self.final_usage = False
            if self.http:
                for choice in choices:
                    delta = _value(choice, "delta")
                    text = _value(delta, "content") or _value(delta, "refusal")
                    if isinstance(text, str):
                        self.quoted_markers += text.count("[DONE]")
                    calls = _value(delta, "tool_calls")
                    if isinstance(calls, list):
                        for call in calls:
                            args = _value(_value(call, "function"), "arguments")
                            if isinstance(args, str):
                                self.quoted_markers += args.count("[DONE]")
        elif choices == [] and raw_usage is not None and self.reported_usage is not None:
            # OpenAI include_usage defines an empty-choices trailer for the
            # whole request. Usage attached to a content delta is insufficient.
            self.final_usage = True

    def confirmed(self, raw_stream, content_parts, tool_parts):
        if self.quoted_markers:
            # A later genuine terminator cannot repair a delta swallowed by
            # the SDK's substring check. Keep counts only, never a second transcript.
            delivered = sum(text.count("[DONE]") for text in content_parts)
            delivered += sum(
                arg.count("[DONE]") for parts in tool_parts.values() for arg in parts["arguments"]
            )
            if delivered < self.quoted_markers:
                return False
        if not self.http:
            # A wrapped LiteLLM iterator may have manufactured both the last
            # choice and its cost. Only an actual received reason counts here.
            received = getattr(raw_stream, "received_finish_reason", _MISSING)
            if received is not _MISSING:
                return isinstance(received, str) and bool(received.strip())
        return self.done or self.reason or self.final_usage


class LiteLLMProviderAdapter:
    """One provider attempt; retry and fallback are intentionally out of scope here."""

    def __init__(
        self,
        client: LiteLLMClient | None = None,
        *,
        egress_policy: ProviderEgressPolicy | None = None,
        egress_transport_factory: TransportFactory | None = None,
    ) -> None:
        self.client = client or _default_client()
        self.egress_policy = egress_policy or ProviderEgressPolicy(
            private_cidrs=get_settings().model_provider_private_cidrs
        )
        self.egress_transport_factory = egress_transport_factory

    def _guarded_client(self, profile, credential, *, response_hook=None, streaming=False):
        return guarded_sdk_client(
            credential.provider,
            credential.base_url,
            credential.secret,
            float(profile.timeout_seconds),
            policy=self.egress_policy,
            transport_factory=self.egress_transport_factory,
            response_hook=response_hook,
            streaming=streaming,
        )

    @staticmethod
    def _raise_provider_error(error, bound):
        # SDKs wrap transport errors. The per-attempt transport records a
        # refusal without retaining the URL, token or SDK exception message.
        blocked = bound is not None and bound.transport.blocked_failure_code is not None
        if isinstance(error, ProviderEgressError) or blocked:
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_TARGET_FORBIDDEN) from None
        if isinstance(error, (ModelGatewayError, ModelAttemptBudgetError)):
            raise error
        raise _normalize_error(error) from None

    @staticmethod
    def prompt_cache_capability(
        profile: ModelProfile, credential: ProviderCredential
    ) -> PromptCacheCapability:
        """Describe documented support without enabling or assuming a cache hit."""
        return prompt_cache_capability(base_url=credential.base_url, model=profile.model)

    async def complete(
        self,
        profile: ModelProfile,
        credential: ProviderCredential,
        request: ModelRequest,
    ) -> ModelResponse:
        payload = _request_payload(profile, credential, request)
        wire_usage = _MISSING

        async def observe_usage(response):
            nonlocal wire_usage
            if response.is_success:
                # HTTPX caches the same non-streaming body for the SDK.
                await response.aread()
                wire_usage = _normalize_usage(_value(response.json(), "usage"))

        bound = None
        try:
            async with self._guarded_client(
                profile, credential, response_hook=observe_usage
            ) as bound:
                payload.update(client=bound.client, api_base=bound.base_url)
                response = await _await_if_needed(self.client.acompletion(**payload))
            return _normalize_response(
                response,
                provider=credential.provider,
                model=profile.model,
                wire_usage=wire_usage,
            )
        except Exception as error:
            self._raise_provider_error(error, bound)

    async def stream(
        self,
        profile: ModelProfile,
        credential: ProviderCredential,
        request: ModelRequest,
    ) -> AsyncIterator[ModelStreamEvent]:
        payload = _request_payload(profile, credential, request, stream=True)
        bound = None
        end = _StreamEnd()
        try:
            async with self._guarded_client(
                profile, credential, response_hook=end.observe, streaming=True
            ) as bound:
                payload.update(client=bound.client, api_base=bound.base_url)
                inner = self._stream_payload(profile, credential, payload, end=end)
                try:
                    async for event in inner:
                        yield event
                finally:
                    await inner.aclose()
        except Exception as error:
            self._raise_provider_error(error, bound)

    async def _stream_payload(
        self,
        profile: ModelProfile,
        credential: ProviderCredential,
        payload: dict[str, Any],
        *,
        end: _StreamEnd | None = None,
    ) -> AsyncIterator[ModelStreamEvent]:
        content_parts: list[str] = []
        tool_parts: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        usage: ModelUsage | None = None
        usage_invalidated = False
        cost_estimate: CostEstimate | None = None
        raw_stream = None
        end = end or _StreamEnd()
        try:
            raw_stream = await _await_if_needed(self.client.acompletion(**payload))
            if hasattr(raw_stream, "__aiter__"):
                async for chunk in raw_stream:
                    if not end.http:
                        end.record(chunk)
                    for event in _stream_events(
                        chunk, content_parts=content_parts, tool_parts=tool_parts
                    ):
                        yield event
                    chunk_usage = _value(chunk, "usage", _MISSING)
                    if chunk_usage is not _MISSING and chunk_usage is not None:
                        usage = _normalize_usage(chunk_usage)
                        usage_invalidated = usage is None
                        if usage_invalidated:
                            cost_estimate = None
                    if not usage_invalidated:
                        cost_estimate = _normalize_cost(chunk) or cost_estimate
                    finish_reason = _stream_finish_reason(chunk) or finish_reason
            else:
                for chunk in raw_stream:
                    if not end.http:
                        end.record(chunk)
                    for event in _stream_events(
                        chunk, content_parts=content_parts, tool_parts=tool_parts
                    ):
                        yield event
                    chunk_usage = _value(chunk, "usage", _MISSING)
                    if chunk_usage is not _MISSING and chunk_usage is not None:
                        usage = _normalize_usage(chunk_usage)
                        usage_invalidated = usage is None
                        if usage_invalidated:
                            cost_estimate = None
                    if not usage_invalidated:
                        cost_estimate = _normalize_cost(chunk) or cost_estimate
                    finish_reason = _stream_finish_reason(chunk) or finish_reason
        except (ModelGatewayError, ModelAttemptBudgetError):
            raise
        except Exception as error:
            raise _normalize_error(error) from None
        finally:
            close = getattr(raw_stream, "aclose", None) or getattr(raw_stream, "close", None)
            if close is not None:
                try:
                    await _await_if_needed(close())
                except Exception as error:
                    # Preserve the original cancellation/provider error and do
                    # not expose SDK exception text (which can contain secrets).
                    logger.warning(
                        "model_provider_stream_close_failed",
                        extra={"failure_type": type(error).__name__},
                    )
        if not end.confirmed(raw_stream, content_parts, tool_parts):
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_STREAM_INTERRUPTED)
        if end.http:
            # LiteLLM fills missing (even partially reported) counts on EOF.
            # Never settle a reservation using those synthetic counts or costs.
            usage = end.reported_usage
            cost_estimate = None
            if not end.reason:
                finish_reason = None
        tool_calls = tuple(_complete_tool_call(parts) for parts in tool_parts.values())
        if cost_estimate is None:
            # A streamed response carries no computed cost: the provider reports
            # tokens, and the price lives in the client's model table. Without
            # this the streaming path is permanently unpriced, which makes a
            # per-run cost ceiling unusable on the only path that matters.
            cost_estimate = _cost_from_usage(_provider_model(credential, profile.model), usage)
        response = ModelResponse(
            content="".join(content_parts),
            provider=credential.provider,
            model=profile.model,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            cost_estimate=cost_estimate,
        )
        if usage is not None:
            yield ModelStreamEvent(event_type=ModelStreamEventType.USAGE, usage=usage)
        yield ModelStreamEvent(event_type=ModelStreamEventType.COMPLETED, response=response)

    async def health(
        self,
        profile: ModelProfile,
        credential: ProviderCredential,
    ) -> None:
        request = ModelRequest(messages=(ModelMessage(role="user", content="ping"),))
        await self.complete(profile, credential, request)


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


__all__ = ["AliyunDeepSeekRequestMode", "LiteLLMProviderAdapter", "LiteLLMClient"]
