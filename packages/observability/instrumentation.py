"""Boundary helpers shared by the API publisher and Celery children."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from contextlib import nullcontext
from typing import Any

from celery import signals
from opentelemetry.trace import SpanKind

from packages.observability.telemetry import Telemetry, start_operation, trace_headers

logger = logging.getLogger(__name__)


def langgraph_span():
    return start_operation("langgraph.run") or nullcontext()


def mcp_span():
    return start_operation("mcp.call", SpanKind.CLIENT) or nullcontext()


def qdrant_span():
    return start_operation("qdrant.request", SpanKind.CLIENT) or nullcontext()


def configured_telemetry(settings: Any, *, worker: bool = False) -> Telemetry | None:
    endpoint = getattr(settings, "otlp_traces_endpoint", "")
    metrics = getattr(settings, "prometheus_enabled", False)
    if not endpoint and not metrics:
        return None
    try:
        return Telemetry(worker=worker, endpoint=endpoint, metrics=metrics)
    except Exception:
        logger.warning("agenthub_telemetry_configuration_invalid")
        return None


def publish_trace(headers=None, **kwargs):
    if isinstance(headers, dict):
        headers.update(trace_headers())


def install_publisher():
    signals.before_task_publish.connect(
        publish_trace, weak=False, dispatch_uid="agenthub.telemetry.publish"
    )


_worker: Telemetry | None = None


def init_worker_telemetry(settings):
    global _worker
    if _worker is None:
        _worker = configured_telemetry(settings, worker=True)
        if _worker:
            install_publisher()


def shutdown_worker_telemetry():
    global _worker
    if _worker:
        _worker.close()
        _worker = None


def task_started(task=None, **kwargs):
    if _worker and task is not None:
        request = task.request
        headers = getattr(request, "headers", None)
        request._agenthub_operation = _worker.root(
            "worker.task", headers if isinstance(headers, Mapping) else {}, SpanKind.CONSUMER
        )


def task_finished(task=None, state=None, **kwargs):
    operation = getattr(task.request, "_agenthub_operation", None) if task else None
    if operation:
        task.request._agenthub_operation = None
        operation.finish("ok" if state == "SUCCESS" else "error")
