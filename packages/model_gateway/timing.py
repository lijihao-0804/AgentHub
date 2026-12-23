"""Request-local gateway timings. Never store provider data or span a consumer yield."""

from __future__ import annotations

import math
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal
from typing import Any, Literal, TypeVar

from packages.observability.contracts import TraceSpan

_T = TypeVar("_T")
_ACTIVE: ContextVar[GatewayTiming | None] = ContextVar("gateway_attempt", default=None)
_DELTAS = frozenset({"first_reasoning_ms", "first_content_ms"})
_ALLOWED = _DELTAS | {"connection_wait_ms", "response_headers_ms"}


def observe(name: str, duration_ms: float) -> None:
    current = _ACTIVE.get()
    if current is None or name not in _ALLOWED:
        return
    # Native decoding also visits complete, non-streaming messages.
    if name in _DELTAS and current.operation != "stream":
        return
    if math.isfinite(duration_ms) and duration_ms >= 0:
        current.values.setdefault(name, round(duration_ms, 3))


def mark_dispatch() -> None:
    """Fence indeterminate sends even with no trace sink or timing samples."""
    current = _ACTIVE.get()
    if current is not None:
        current.send_started = True


def record_connection(reused: bool) -> None:
    """Record observed HTTP transport evidence only for the active attempt."""
    current = _ACTIVE.get()
    if current is not None and type(reused) is bool and current.connection_reused is None:
        current.connection_reused = reused


def mark(name: str) -> None:
    current = _ACTIVE.get()
    if current is not None:
        observe(name, (time.perf_counter() - current.started) * 1000)


def record_native_price(signature: str, amount: Decimal, savings: Decimal | None) -> None:
    """Bind a native quote to the current physical send, without retaining the request."""
    current = _ACTIVE.get()
    if current is not None:
        current.price = (signature, amount, savings)


class GatewayTiming:
    """First events of the final physical attempt relative to logical generation start."""

    def __init__(
        self,
        span: TraceSpan,
        started: float,
        prepare_ms: float | None = None,
        *,
        operation: Literal["generate", "stream"] | None = None,
        context_ms: float | None = None,
        signature: str | None = None,
    ):
        self.span = span
        self.operation = (
            operation if type(operation) is str and operation in ("generate", "stream") else None
        )
        self.context_ms = context_ms
        self.signature = signature
        self.mode: str | None = None
        self.started = started
        self.prepare_ms = prepare_ms
        self.values: dict[str, float] = {}
        self.adapter: str | None = None
        self.attempt_started: float | None = None
        self.attempts_started = 0
        self.connection_reused: bool | None = None
        self.send_started = False
        self.price: tuple[str, Decimal, Decimal | None] | None = None

    def begin(self, adapter: str | None, mode: str | None = None) -> None:
        self.attempts_started += 1
        self.connection_reused = None
        self.send_started = False
        self.price = None
        self.mode = mode
        self.values.clear()
        self.adapter = adapter
        self.attempt_started = time.perf_counter()

    def _project_price(self, data: dict[str, Any]) -> None:
        # The response only prices the final attempt. A timeout or a rejected
        # completion may also be billable, even if the fallback later succeeded.
        if self.price is not None:
            signature, amount, savings = self.price
            if data.get("estimated_cost") == amount and data.get("currency") == "CNY":
                data["pricing_signature"] = signature
                if savings is not None:
                    data["cache_savings"] = savings
        attempts = data.get("attempt_count")
        if type(attempts) is int and attempts == self.attempts_started == 1:
            return
        for field in ("estimated_cost", "currency", "pricing_signature", "cache_savings"):
            if field in data:
                data[f"last_attempt_{field}"] = data.pop(field)

    @contextmanager
    def bind(self) -> Iterator[None]:
        token = _ACTIVE.set(self)
        try:
            yield
        finally:
            _ACTIVE.reset(token)

    async def stream(self, events: AsyncIterator[_T], timeout: float) -> AsyncIterator[_T]:
        import asyncio

        if self.operation is None:
            self.operation = "stream"
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            while True:
                try:
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError
                    with self.bind():
                        async with asyncio.timeout_at(deadline):
                            event = await anext(events)
                except StopAsyncIteration:
                    return
                yield event
        finally:
            close = getattr(events, "aclose", None)
            if close is not None:
                await close()

    async def end(
        self,
        *,
        attributes: Mapping[str, Any] | None = None,
        status: str = "ok",
        failure_code: str | None = None,
    ) -> None:
        data = dict(attributes or {})
        # Neither a response attribute nor a capability declaration proves a delta.
        data.pop("operation", None)
        data.pop("connection_reused", None)
        if self.connection_reused is not None:
            data["connection_reused"] = self.connection_reused
        for key in _DELTAS:
            data.pop(key, None)
        if self.operation is not None:
            data["operation"] = self.operation
        data.update(self.values)
        self._project_price(data)
        now = time.perf_counter()
        data["total_ms"] = round((now - self.started) * 1000, 3)
        if self.prepare_ms is not None:
            data["gateway_prepare_ms"] = round(self.prepare_ms, 3)
        if self.context_ms is not None and math.isfinite(self.context_ms) and self.context_ms >= 0:
            data["context_build_ms"] = round(self.context_ms, 3)
        if self.mode in {"off", "low", "high", "default"}:
            data["reasoning_mode"] = self.mode
        if self.signature is not None and self.adapter in {"native", "litellm"}:
            data["gateway_signature"] = self.signature
        if self.adapter in {"native", "litellm"}:
            data["gateway_adapter"] = self.adapter
        output = data.get("output_tokens")
        if (
            type(output) is int
            and output > 0
            and self.attempt_started is not None
            and now > self.attempt_started
            and status == "ok"
        ):
            data["output_tokens_per_second"] = round(output / (now - self.attempt_started), 3)
        await self.span.end(attributes=data, status=status, failure_code=failure_code)
