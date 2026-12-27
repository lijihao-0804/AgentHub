"""Provider-neutral production trace sink with redacted structured logging."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping
from decimal import Decimal
from itertools import islice
from typing import Any

from packages.core.redaction import redact_value as _redact_value
from packages.observability.contracts import TraceSpan
from packages.observability.telemetry import start_operation
from packages.observability.timing import _gateway_fields

logger = logging.getLogger("agenthub.observability")
_REDACTED_KEY_PARTS = (
    "prompt",
    "content",
    "credential",
    "secret",
    "password",
    "argument",
    "apikey",
    "authorization",
    "cookie",
    "privatekey",
    "input",
    "output",
    "answer",
    "query",
    "response",
)
_REDACTED_TOKEN_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "bearer_token",
        "api_token",
    }
)
_COMPACT_TOKEN_KEYS = frozenset(key.replace("_", "") for key in _REDACTED_TOKEN_KEYS)


def _safe_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 4:
        return "[REDACTED_NESTING]"
    if isinstance(value, str):
        return _redact_value(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() else "[REDACTED_DECIMAL]"
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, nested in islice(value.items(), 32):
            if not isinstance(key, str) or _is_redacted_key(key, nested):
                continue
            result[str(key)] = _safe_value(nested, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_safe_value(item, depth=depth + 1) for item in value[:32]]
    return "[REDACTED_OBJECT]"


def _is_redacted_key(key: Any, value: Any = None) -> bool:
    normalized = "".join(char for char in key.lower() if char.isalnum())
    if _redact_value(key) != key:
        return True
    if normalized in {
        "inputtokens",
        "outputtokens",
        "cachedinputtokens",
        "totalinputtokens",
        "totaloutputtokens",
        "maxoutputtokens",
        "responsestatuscode",
        "responsems",
    }:
        return type(value) not in (int, float)
    return normalized in _COMPACT_TOKEN_KEYS or any(
        part in normalized for part in _REDACTED_KEY_PARTS
    )


def _safe_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in (attributes or {}).items():
        if type(key) is str and key in {
            "first_content_ms",
            "model",
            "provider",
            "connection_reused",
            "transport_failure",
        }:
            result.update(_gateway_fields({key: value}))
            continue
        if not isinstance(key, str) or _is_redacted_key(key, value):
            continue
        normalized = key.lower()
        if isinstance(value, Decimal):
            if normalized == "estimated_cost" and value.is_finite() and value >= 0:
                result[str(key)] = str(value)
            continue
        result[str(key)] = _safe_value(value)
    return result


def _model_fields(
    attributes: Mapping[str, Any] | None,
    *,
    correlated: bool,
    status: str | None = None,
    failure_code: str | None = None,
) -> dict[str, Any]:
    data = attributes or {}
    result = _gateway_fields(data, status=status, failure_code=failure_code)
    attempt = data.get("attempt")
    if type(attempt) is int and 0 <= attempt < 2**63:
        result["attempt"] = attempt
    if type(data.get("output_limit_reached")) is bool:
        result["output_limit_reached"] = data["output_limit_reached"]
    if not correlated:
        for key in ("run_id", "request_id", "trace_id", "workspace_id", "profile_id"):
            value = data.get(key)
            if (
                type(value) is str
                and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value)
                and _redact_value(value) == value
            ):
                result[key] = value
    return result


class SafeTraceSpan:
    def __init__(self, name: str, attributes: Mapping[str, Any] | None) -> None:
        self.name = name
        self.operation = start_operation(name)
        self.model_span = name in ("model.generate", "model.empty_response")
        if self.model_span:
            self.attributes = _model_fields(attributes, correlated=self.operation is not None)
        else:
            self.attributes = {} if self.operation else _safe_attributes(attributes)
        # Citation QA reports a length stop at span creation. Preserve just
        # that boolean without allowing output-bearing keys in generic logs.
        self.qa_limit_reached = None
        if type(name) is str and name == "knowledge.qa.output_failure" and attributes is not None:
            limit = attributes.get("output_limit_reached")
            if type(limit) is bool:
                self.qa_limit_reached = limit
        self.started = time.perf_counter()
        self.ended = False

    async def end(
        self,
        *,
        attributes: Mapping[str, Any] | None = None,
        status: str = "ok",
        failure_code: str | None = None,
    ) -> None:
        if self.ended:
            return
        self.ended = True
        if self.operation:
            self.operation.finish(status)
        try:
            if self.model_span:
                payload = {
                    **self.attributes,
                    **_model_fields(
                        attributes,
                        correlated=self.operation is not None,
                        status=status,
                        failure_code=failure_code,
                    ),
                    "span": self.name,
                }
                if self.operation:
                    payload.update(self.operation.log_fields())
            elif self.operation:
                payload = self.operation.log_fields()
            else:
                payload = {
                    **self.attributes,
                    **_safe_attributes(attributes),
                    "span": _redact_value(self.name),
                    "status": _redact_value(status),
                    "failure_code": _redact_value(failure_code) if failure_code else None,
                }
            if self.qa_limit_reached is not None:
                payload["output_limit_reached"] = self.qa_limit_reached
            payload["latency_ms"] = round((time.perf_counter() - self.started) * 1000, 3)
            logger.info("agenthub_trace_span", extra={"trace_span": payload})
        except Exception:
            # Observability is fail-open and must not affect business execution.
            return


class ProductionTraceSink:
    """Keep local redacted logging and join the active API or worker operation."""

    async def start_span(
        self,
        name: str,
        attributes: Mapping[str, Any] | None = None,
    ) -> TraceSpan:
        return SafeTraceSpan(name, attributes)


__all__ = ["ProductionTraceSink", "SafeTraceSpan"]
