"""Request-local gateway timings. Never store provider data or span a consumer yield."""

from __future__ import annotations

import math
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

from packages.observability.contracts import TraceSpan

_T = TypeVar("_T")
_ACTIVE: ContextVar[GatewayTiming | None] = ContextVar("gateway_attempt", default=None)
_ALLOWED = frozenset(
    {"connection_wait_ms", "response_headers_ms", "first_reasoning_ms", "first_content_ms"}
)


def observe(name: str, duration_ms: float) -> None:
    current = _ACTIVE.get()
    if current is not None and name in _ALLOWED and math.isfinite(duration_ms) and duration_ms >= 0:
        current.values.setdefault(name, round(duration_ms, 3))


def mark(name: str) -> None:
    current = _ACTIVE.get()
    if current is not None:
        observe(name, (time.perf_counter() - current.started) * 1000)


class GatewayTiming:
    """First events of the final physical attempt relative to logical generation start."""

    def __init__(
        self,
        span: TraceSpan,
        started: float,
        prepare_ms: float | None = None,
        *,
        context_ms: float | None = None,
        signature: str | None = None,
    ):
        self.span = span
        self.context_ms = context_ms
        self.signature = signature
        self.mode: str | None = None
        self.started = started
        self.prepare_ms = prepare_ms
        self.values: dict[str, float] = {}
        self.adapter: str | None = None
        self.attempt_started: float | None = None

    def begin(self, adapter: str | None, mode: str | None = None) -> None:
        self.mode = mode
        self.values.clear()
        self.adapter = adapter
        self.attempt_started = time.perf_counter()

    @contextmanager
    def bind(self) -> Iterator[None]:
        token = _ACTIVE.set(self)
        try:
            yield
        finally:
            _ACTIVE.reset(token)

    async def stream(self, events: AsyncIterator[_T], timeout: float) -> AsyncIterator[_T]:
        import asyncio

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
        data.update(self.values)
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
