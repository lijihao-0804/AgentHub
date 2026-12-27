"""Classify one native attempt. The gateway alone decides whether to retry."""

import re
from datetime import UTC, datetime
from typing import Any

import httpcore
import httpx

from packages.core.canonical.json_parse import load_unique_json
from packages.model_gateway.egress import ProviderEgressError
from packages.model_gateway.errors import ModelGatewayError, ProviderRejection
from packages.model_gateway.errors import ModelGatewayErrorCode as Code
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError

_CONTEXT_CODES = {
    "context_length_exceeded",
    "context_window_exceeded",
    "prompt_too_long",
    "input_too_long",
    "input_length_exceeded",
}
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


def _rejection(response: httpx.Response) -> Code:
    """Read only explicit error fields from a buffered, bounded JSON envelope."""
    try:
        if len(response.content) > 65536:
            return Code.MODEL_BAD_RESPONSE
        body = load_unique_json(response.content.decode("utf-8"))
    except (httpx.ResponseNotRead, ValueError, RecursionError):
        return Code.MODEL_BAD_RESPONSE
    if not isinstance(body, dict):
        return Code.MODEL_BAD_RESPONSE
    detail = body.get("error", body)
    if not isinstance(detail, dict):
        return Code.MODEL_BAD_RESPONSE
    fields = {
        key: value[:8192].strip().lower()
        for key in ("code", "type", "param", "message")
        if isinstance(value := detail.get(key), str)
    }
    if (
        fields.get("code") in _CONTEXT_CODES
        or fields.get("type") in _CONTEXT_CODES
        or _CONTEXT_MESSAGE.search(fields.get("message", ""))
    ):
        return Code.MODEL_CONTEXT_LENGTH_EXCEEDED
    if any(
        marker in field
        for field in fields.values()
        for marker in ("response_format", "structured_output", "json_schema")
    ):
        return Code.MODEL_CAPABILITY_MISMATCH
    return Code.MODEL_BAD_RESPONSE


def _retry_after(response: httpx.Response) -> float | None:
    # ModelGatewayError caps delays. Reject duplicate, signed and non-finite values.
    values = response.headers.get_list("retry-after")
    if len(values) != 1 or len(values[0]) > 128:
        return None
    raw = values[0].strip()
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
        return float(raw)
    try:
        when = datetime.strptime(raw, "%a, %d %b %Y %H:%M:%S GMT").replace(tzinfo=UTC)
    except ValueError:
        return None
    delay = (when - datetime.now(UTC)).total_seconds()
    return delay if delay >= 0 else None


def _status_error(response: httpx.Response) -> ModelGatewayError:
    status = response.status_code
    if 300 <= status < 400:
        return ModelGatewayError(Code.MODEL_TARGET_FORBIDDEN)
    if status in (401, 403):
        return ModelGatewayError(Code.MODEL_AUTH_FAILED)
    if status in (400, 422):
        return ProviderRejection(_rejection(response))
    if status == 429:
        code = Code.MODEL_RATE_LIMITED
    elif status == 408:
        code = Code.MODEL_TIMEOUT
    elif 500 <= status < 600:
        code = Code.MODEL_PROVIDER_UNAVAILABLE
    else:
        return ModelGatewayError(Code.MODEL_BAD_RESPONSE)
    return ProviderRejection(code, retryable=True, retry_after_seconds=_retry_after(response))


def normalize_error(error: Exception, bound: Any = None) -> Exception:
    """Return safe exceptions only. Callers raise the result with 'from None'."""
    if isinstance(error, ModelAttemptBudgetError):
        return error
    transport = getattr(bound, "transport", None)
    blocked = getattr(transport, "blocked_failure_code", None) is not None
    if isinstance(error, ProviderEgressError) or blocked:
        return ModelGatewayError(Code.MODEL_TARGET_FORBIDDEN)
    if isinstance(error, ModelGatewayError):
        return error
    if isinstance(error, httpx.HTTPStatusError):
        return _status_error(error.response)
    # The pinned transport can surface httpcore exceptions directly.
    if isinstance(error, (TimeoutError, httpx.TimeoutException, httpcore.TimeoutException)):
        return ModelGatewayError(Code.MODEL_TIMEOUT, retryable=True)
    if isinstance(error, (httpx.NetworkError, httpcore.NetworkError, ConnectionError)):
        return ModelGatewayError(Code.MODEL_PROVIDER_UNAVAILABLE, retryable=True)
    # Includes protocol violations, invalid JSON, decoder errors and unknown failures.
    return ModelGatewayError(Code.MODEL_BAD_RESPONSE)
