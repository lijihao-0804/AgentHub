"""Observability boundary."""

from typing import TYPE_CHECKING

from packages.observability.noop import NoopTraceSink, NoopTraceSpan

if TYPE_CHECKING:
    from packages.observability.metrics import MetricsQueryService, normalize_window
    from packages.observability.runs import RunQueryService, classify_failure
    from packages.observability.safe import ProductionTraceSink, SafeTraceSpan


def __getattr__(name: str):
    """Keep service imports out of contract and model initialization."""
    if name in {"MetricsQueryService", "normalize_window"}:
        from packages.observability import metrics

        return getattr(metrics, name)
    if name in {"RunQueryService", "classify_failure"}:
        from packages.observability import runs

        return getattr(runs, name)
    if name in {"ProductionTraceSink", "SafeTraceSpan"}:
        from packages.observability import safe

        return getattr(safe, name)
    raise AttributeError(name)


__all__ = [
    "NoopTraceSink",
    "NoopTraceSpan",
    "MetricsQueryService",
    "normalize_window",
    "ProductionTraceSink",
    "RunQueryService",
    "SafeTraceSpan",
    "classify_failure",
]
