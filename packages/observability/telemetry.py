"""Private tracing pipeline. Only fixed operation names and outcomes leave this process."""

from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from contextvars import ContextVar
from decimal import Decimal
from http.client import HTTPConnection, HTTPSConnection
from urllib.parse import urlsplit

from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased
from opentelemetry.trace import SpanKind, StatusCode, get_current_span, set_span_in_context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.multiprocess import MultiProcessCollector

_OPERATIONS = frozenset(
    {
        "api.request",
        "worker.task",
        "langgraph.run",
        "mcp.call",
        "qdrant.request",
        "agent.run",
        "agent.context_budget",
        "model.generate",
        "tool.execute",
        "knowledge.retrieve",
        "knowledge.rerank",
        "knowledge.qa.output_normalized",
        "knowledge.qa.output_failure",
        "evaluation.experiment.run",
        "evaluation.case",
    }
)
_PROPAGATOR = TraceContextTextMapPropagator()
_EXTRACTION_OUTCOMES = frozenset({"completed", "empty", "skipped", "failed", "unknown"})
_CURRENCIES = frozenset({"USD", "CNY", "EUR", "GBP", "JPY", "HKD", "CAD", "AUD", "SGD"})
_EXTRACTION_METRICS = frozenset(
    {
        "agenthub_memory_extractions",
        "agenthub_memory_extraction_pricing",
        "agenthub_memory_extraction_cost",
    }
)


class _AgentHubCollector(MultiProcessCollector):
    def collect(self):
        for metric in super().collect():
            if (
                metric.name
                in {"agenthub_operations", "agenthub_operation_seconds"} | _EXTRACTION_METRICS
            ):
                yield metric


class OtlpExporter(SpanExporter):
    """OTLP/HTTP protobuf with no ambient headers, redirects, response logs or retries."""

    def __init__(self, endpoint: str):
        url = urlsplit(endpoint)
        if (
            not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or url.path not in ("", "/", "/v1/traces")
            or not (
                url.scheme == "https"
                or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost"))
            )
        ):
            raise ValueError("Invalid OTLP collector endpoint")
        self.host = url.hostname
        self.port = url.port
        self.connection = HTTPSConnection if url.scheme == "https" else HTTPConnection

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            connection = self.connection(self.host, self.port, timeout=3)
            try:
                connection.request(
                    "POST",
                    "/v1/traces",
                    encode_spans(spans).SerializeToString(),
                    {"Content-Type": "application/x-protobuf"},
                )
                if connection.getresponse().status == 200:
                    return SpanExportResult.SUCCESS
            finally:
                connection.close()
        except Exception:
            pass
        return SpanExportResult.FAILURE


class Telemetry:
    def __init__(self, *, worker: bool = False, endpoint: str = "", metrics: bool = False):
        self.registry = CollectorRegistry()
        self.count = self.duration = None
        self.extractions = self.extraction_pricing = self.extraction_cost = None
        if metrics:
            self.extractions = Counter(
                "agenthub_memory_extractions",
                "Committed terminal memory extraction jobs",
                ("outcome",),
                registry=self.registry,
            )
            self.extraction_pricing = Counter(
                "agenthub_memory_extraction_pricing",
                "Extraction responses by price availability",
                ("pricing",),
                registry=self.registry,
            )
            self.extraction_cost = Counter(
                "agenthub_memory_extraction_cost",
                "Extraction cost in currency units",
                ("currency", "pricing"),
                registry=self.registry,
            )
            labels = ("operation", "outcome")
            self.count = Counter(
                "agenthub_operations", "Completed operations", labels, registry=self.registry
            )
            self.duration = Histogram(
                "agenthub_operation_seconds", "Operation duration", labels, registry=self.registry
            )
            # Set PROMETHEUS_MULTIPROC_DIR before importing prometheus_client.
            if not worker and os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
                self.registry = CollectorRegistry()
                _AgentHubCollector(self.registry)
        self.provider = self.tracer = None
        if endpoint:
            try:
                exporter = OtlpExporter(endpoint)
            except ValueError:
                if not metrics:
                    raise
                logging.getLogger(__name__).warning("agenthub_otlp_endpoint_invalid")
                return
            try:
                service = "agenthub-worker" if worker else "agenthub-api"
                self.provider = TracerProvider(
                    resource=Resource({"service.name": service}),
                    sampler=ParentBased(ALWAYS_ON),
                    shutdown_on_exit=False,
                )
                self.provider.add_span_processor(BatchSpanProcessor(exporter))
                self.tracer = self.provider.get_tracer("agenthub")
            except Exception:
                self.close()
                self.provider = self.tracer = None
                if not metrics:
                    raise
                logging.getLogger(__name__).warning("agenthub_otlp_start_failed")

    def memory_outcome(self, outcome: str, count: int = 1) -> None:
        if (
            self.extractions is not None
            and outcome in _EXTRACTION_OUTCOMES
            and type(count) is int
            and count > 0
        ):
            self.extractions.labels(outcome).inc(count)

    def memory_price(self, cost) -> None:
        """One receipt per returned model response. Never sum unlike currencies."""
        if self.extraction_pricing is None:
            return
        pricing = "missing" if cost is None else "invalid"
        amount = getattr(cost, "amount", None)
        currency = getattr(cost, "currency", None)
        estimated = getattr(cost, "is_estimate", None)
        if (
            isinstance(amount, Decimal)
            and amount.is_finite()
            and amount >= 0
            and math.isfinite(float(amount))
            and type(estimated) is bool
            and isinstance(currency, str)
        ):
            if currency in _CURRENCIES:
                pricing = "estimated" if estimated else "reported"
                self.extraction_cost.labels(currency, pricing).inc(float(amount))
            else:
                pricing = "unsupported"
        self.extraction_pricing.labels(pricing).inc()

    def scrape(self) -> bytes:
        return generate_latest(self.registry)

    def close(self):
        if self.provider:
            with suppress(Exception):
                self.provider.shutdown()

    def root(self, name: str, headers: Mapping, kind: SpanKind) -> Operation:
        # Start with a clean context even for invalid input or nested eager tasks.
        parent = Context()
        value = headers.get("traceparent")
        if self.tracer and isinstance(value, str) and len(value) == 55 and value.startswith("00-"):
            with suppress(Exception):
                parent = _PROPAGATOR.extract({"traceparent": value}, context=parent)
        return Operation(self, name, kind, parent, None)


_current: ContextVar[Operation | None] = ContextVar("agenthub_operation", default=None)


def _active() -> Operation | None:
    current = _current.get()
    while current and current.finished:
        current = current.previous
    return current


class Operation:
    def __init__(
        self,
        runtime: Telemetry,
        name: str,
        kind: SpanKind,
        parent: Context,
        previous: Operation | None,
    ):
        self.runtime = runtime
        self.name = name if name in _OPERATIONS else "other"
        self.previous = previous
        self.outcome = "ok"
        self.finished = False
        self.started = time.perf_counter()
        self.context = parent
        self.span = None
        if runtime.tracer:
            with suppress(Exception):
                self.span = runtime.tracer.start_span(self.name, context=parent, kind=kind)
                self.context = set_span_in_context(self.span, parent)
        self.outer = _active()
        _current.set(self)

    def finish(self, status: str = "ok"):
        if self.finished:
            return
        self.finished = True
        if _current.get() is self or self.previous is None:
            outer = self.outer
            while outer and outer.finished:
                outer = outer.previous
            _current.set(outer)
        outcome = status if status in ("ok", "cancelled") else "error"
        self.outcome = outcome
        if self.span:
            with suppress(Exception):
                self.span.set_status(StatusCode.OK if outcome == "ok" else StatusCode.ERROR)
                self.span.end()
        if self.runtime.count is not None:
            with suppress(Exception):
                self.runtime.count.labels(self.name, outcome).inc()
                self.runtime.duration.labels(self.name, outcome).observe(
                    time.perf_counter() - self.started
                )

    def log_fields(self) -> dict[str, str]:
        fields = {"span": self.name, "status": self.outcome}
        context = get_current_span(self.context).get_span_context()
        if context.is_valid:
            fields["trace_id"] = format(context.trace_id, "032x")
            fields["span_id"] = format(context.span_id, "016x")
        return fields

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.finish("error" if exc_type else "ok")


def start_operation(name: str, kind: SpanKind = SpanKind.INTERNAL) -> Operation | None:
    current = _active()
    if current:
        return Operation(current.runtime, name, kind, current.context, current)
    return None


def trace_headers() -> dict[str, str]:
    """For trusted outbound requests only. Never pass baggage or tracestate."""
    headers: dict[str, str] = {}
    current = _active()
    if current and current.runtime.tracer:
        with suppress(Exception):
            _PROPAGATOR.inject(headers, context=current.context)
    return headers
