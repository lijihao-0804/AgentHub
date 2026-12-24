"""Request-local, content-free timings layered over the existing TraceSpan contract."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from packages.observability.contracts import TraceSpan

_MEASUREMENTS = (
    "context_build_ms",
    "gateway_prepare_ms",
    "connection_wait_ms",
    "response_headers_ms",
    "first_reasoning_ms",
    "first_content_ms",
    "total_ms",
    "output_tokens_per_second",
)
_COUNTS = ("cached_tokens", "input_tokens", "output_tokens", "total_tokens", "attempt_count")
_LABELS = {
    "operation": {"generate", "stream"},
    "gateway_adapter": {"native", "litellm"},
    "reasoning_mode": {"default", "off", "low", "high", "auto"},
    "transport_failure": {"timeout", "protocol"},
    "provider": {
        "deepseek",
        "openai",
        "openai-compatible",
        "openai_compatible",
        "aliyun",
        "dashscope",
    },
}
_FAILURES = frozenset(
    """
    CANCELLED UNKNOWN_OUTCOME RATE_LIMITED AGENT_VERSION_MODEL_BINDING_INVALID
    MODEL_FAILED MODEL_AUTH_FAILED MODEL_BAD_RESPONSE MODEL_CAPABILITY_MISMATCH
    MODEL_CONTEXT_LENGTH_EXCEEDED MODEL_PROFILE_DISABLED MODEL_PROVIDER_UNAVAILABLE
    MODEL_RATE_LIMITED MODEL_STREAM_INTERRUPTED MODEL_TARGET_FORBIDDEN MODEL_TIMEOUT
    SUPPORT_PILOT_BINDING_REQUIRED CASE_BUDGET_BRIDGE_UNAVAILABLE WORKSPACE_COST_LIMIT
    WORKSPACE_BOUND_UNAVAILABLE WORKSPACE_SCOPE_INVALID WORKSPACE_QUOTA_UNAVAILABLE
    RUN_BUDGET_ATTEMPT_REPLAYED RUN_BUDGET_ATTEMPT_IDENTITY_INVALID RUN_BUDGET_BINDING_MISMATCH
    RUN_BUDGET_BINDING_UNAVAILABLE RUN_BUDGET_RESERVATION_FAILED RUN_BUDGET_UNKNOWN_OUTCOME_FAILED
    RUN_BUDGET_UPPER_BOUND_EXCEEDED RUN_BUDGET_UPPER_BOUND_INVALID
    RUN_BUDGET_UPPER_BOUND_UNAVAILABLE RUN_BUDGET_CONSERVATIVE_MAXIMUM_REQUIRED
    RUN_BUDGET_ACCOUNT_CONFLICT RUN_BUDGET_ACCOUNT_INVARIANT RUN_BUDGET_ACCOUNT_NOT_FOUND
    RUN_BUDGET_ACCOUNT_UNAVAILABLE RUN_BUDGET_AMOUNT_PRECISION_EXCEEDED RUN_BUDGET_ATTEMPT_CONFLICT
    RUN_BUDGET_ATTEMPT_INVARIANT RUN_BUDGET_ATTEMPT_NOT_FOUND RUN_BUDGET_ATTEMPT_STATE_CONFLICT
    RUN_BUDGET_CASE_ATTEMPT_REPLAYED RUN_BUDGET_CASE_FIELDS_NOT_ALLOWED RUN_BUDGET_CURRENCY_MISMATCH
    RUN_BUDGET_INSUFFICIENT_FUNDS RUN_BUDGET_RUN_NOT_FOUND RUN_BUDGET_SETTLEMENT_CONFLICT
    """.split()
)
# Deployment aliases can contain tenant names or entire URLs. Only expose public
# model families with bounded version suffixes, never arbitrary config labels.
_MODEL = re.compile(
    r"(?:(?:openai|deepseek)/)?(?:deepseek-"
    r"(?:chat|reasoner|flash|pro|v[0-9](?:[.][0-9])?(?:-flash|-pro)?)"
    r"|qwen(?:[0-9](?:[.][0-9])?)?-(?:flash|turbo|plus|max)"
    r"|(?:gpt-[0-9](?:[.][0-9]|o)?|o[1-9])(?:-mini|-nano|-pro)?)"
    r"(?:-[0-9]{4}(?:-[0-9]{2}-[0-9]{2})?)?"
)


def _number(value: Any) -> bool:
    return (type(value) is int and 0 <= value < 2**63) or (
        type(value) is float and math.isfinite(value) and value >= 0
    )


def _gateway_fields(
    attributes: Mapping[str, Any], *, status: str | None = None, failure_code: str | None = None
) -> dict[str, Any]:
    """Closed scalar vocabulary shared by evaluation and the production span."""
    fields: dict[str, Any] = {}
    operation = attributes.get("operation")
    streaming = type(operation) is str and operation == "stream"
    for key in _MEASUREMENTS:
        if key in ("first_content_ms", "first_reasoning_ms") and not streaming:
            continue
        value = attributes.get(key)
        if _number(value):
            fields[key] = value
    for key in _COUNTS:
        value = attributes.get(key)
        if type(value) is int and _number(value):
            fields[key] = value
    if fields.get("cached_tokens", 0) > fields.get("input_tokens", math.inf):
        fields.pop("cached_tokens")
    for key, allowed in _LABELS.items():
        value = attributes.get(key)
        if type(value) is str and value in allowed:
            fields[key] = value
    for key, pattern in (
        ("model", _MODEL),
        ("currency", r"[A-Z]{3}"),
        ("gateway_signature", r"[a-f0-9]{64}"),
    ):
        value = attributes.get(key)
        if type(value) is str and re.fullmatch(pattern, value):
            fields[key] = value
    if type(status) is str and status in {"ok", "error", "cancelled", "failed"}:
        fields["status"] = status
    if type(failure_code) is str and failure_code in _FAILURES:
        fields["failure_code"] = failure_code
    for key in ("fallback_used", "output_limit_reached", "connection_reused"):
        value = attributes.get(key)
        if type(value) is bool:
            fields[key] = value
    cost = attributes.get("estimated_cost")
    if type(cost) is Decimal and cost.is_finite() and cost >= 0:
        # Ordinary tiny estimates must survive the JSON logger's fixed-point
        # allowlist. Never expand an arbitrary exponent into a huge string.
        fields["estimated_cost"] = (
            format(cost, "f")
            if -38 <= cost.as_tuple().exponent and cost.adjusted() < 40
            else str(cost)
        )
    elif _number(cost):
        fields["estimated_cost"] = cost
    return fields


@dataclass
class TimingCapture:
    started: float = field(default_factory=time.perf_counter)
    first_visible_ms: float | None = None
    stages: dict[str, list[float]] = field(default_factory=dict)
    provider_attempt_count: int = 0
    known_usage_count: int = 0
    known_cost_count: int = 0
    model_calls: int = 0
    gateway_calls: list[dict[str, Any]] = field(default_factory=list)

    def visible_text(self) -> None:
        if self.first_visible_ms is None:
            self.first_visible_ms = (time.perf_counter() - self.started) * 1000

    def count_receipt(self, attributes: Mapping[str, Any]) -> None:
        self.known_usage_count += int(attributes.get("total_tokens") is not None)
        self.known_cost_count += int(attributes.get("estimated_cost") is not None)

    def projection(self) -> dict[str, Any]:
        return {
            "clock": "process_monotonic",
            "origin": "evaluation_execution_start",
            "server_ttft_ms": self.first_visible_ms,
            "server_ttft_missing_reason": (
                "no_streamed_visible_text" if self.first_visible_ms is None else None
            ),
            "billing": {
                "collection_complete": self.model_calls > 0,
                "provider_attempt_count": self.provider_attempt_count,
                "known_usage_count": self.known_usage_count,
                "known_cost_count": self.known_cost_count,
            },
            "stage_durations_ms": {key: list(values) for key, values in self.stages.items()},
            "gateway_calls": [dict(call) for call in self.gateway_calls],
        }


_capture: ContextVar[TimingCapture | None] = ContextVar("agenthub_timing_capture", default=None)


@dataclass
class _ModelStage:
    starts: int = 0
    fields: dict[str, float | str] = field(default_factory=dict)

    def record(self, attributes: Mapping[str, Any]) -> None:
        # Read only stage evidence. In particular, never copy the evaluation
        # projection (which may include a gateway signature) into a model step.
        fields = _gateway_fields(
            {key: attributes.get(key) for key in ("operation", *_STAGE_FIELDS)}
        )
        self.fields = {key: fields[key] for key in _STAGE_FIELDS if key in fields}


_model_stage: ContextVar[_ModelStage | None] = ContextVar("agenthub_model_stage", default=None)
_STAGE_FIELDS = ("response_headers_ms", "first_reasoning_ms", "first_content_ms", "reasoning_mode")


@contextmanager
def capture_model_stage_timing() -> Iterator[dict[str, float | str]]:
    """Snapshot one logical gateway call on exit, leaving any evaluation capture intact.

    Scope each invocation separately, including a fresh scope for a compacted retry.
    Durations are relative to gateway start. Missing or ambiguous evidence stays absent.
    """
    stage = _ModelStage()
    result: dict[str, float | str] = {}
    token = _model_stage.set(stage)
    try:
        yield result
    finally:
        _model_stage.reset(token)
        if stage.starts == 1:
            result.update(stage.fields)


@contextmanager
def capture_timings() -> Iterator[TimingCapture]:
    capture = TimingCapture()
    token = _capture.set(capture)
    try:
        yield capture
    finally:
        _capture.reset(token)


def mark_visible_text() -> None:
    capture = _capture.get()
    if capture is not None:
        capture.visible_text()


class _TimedSpan:
    def __init__(
        self, span: TraceSpan, name: str, capture: TimingCapture | None, stage: _ModelStage | None
    ) -> None:
        self.span, self.name, self.capture = span, name, capture
        self.stage = stage
        self.started = time.perf_counter() if capture is not None else 0.0
        self.ended = False

    async def end(
        self,
        *,
        attributes: Mapping[str, Any] | None = None,
        status: str = "ok",
        failure_code: str | None = None,
    ) -> None:
        first_end = not self.ended
        self.ended = True
        if first_end and self.stage is not None:
            self.stage.record(attributes or {})
        if first_end and self.capture is not None:
            if self.name == "model.generate":
                call = _gateway_fields(attributes or {}, status=status, failure_code=failure_code)
                # The safe log keeps exact Decimal text. Metrics consume JSON numbers.
                cost = call.get("estimated_cost")
                if isinstance(cost, str):
                    amount = float(cost)
                    if math.isfinite(amount) and (amount or Decimal(cost).is_zero()):
                        call["estimated_cost"] = amount
                    else:
                        del call["estimated_cost"]
                self.capture.gateway_calls.append(call)
                attempts = call.get("attempt_count")
                if type(attempts) is int and attempts > 0:
                    self.capture.model_calls += 1
                    self.capture.provider_attempt_count += attempts
                    self.capture.count_receipt(call)
            elif self.name == "model.empty_response" and attributes is not None:
                # The logical call already counts this send in its attempt_count.
                self.capture.count_receipt(_gateway_fields(attributes))
            self.capture.stages.setdefault(self.name, []).append(
                (time.perf_counter() - self.started) * 1000
            )
        await self.span.end(attributes=attributes, status=status, failure_code=failure_code)


def timed_span(span: TraceSpan, name: str) -> TraceSpan:
    capture = _capture.get()
    stage = _model_stage.get() if name == "model.generate" else None
    if stage is not None:
        stage.starts += 1
    if capture is None and stage is None:
        return span
    return _TimedSpan(span, name, capture, stage)
