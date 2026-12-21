from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from celery import signals
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.trace import SpanKind
from pydantic import SecretStr

from apps.api.observability import install_observability
from packages.observability import ProductionTraceSink, instrumentation, telemetry
from packages.observability.instrumentation import langgraph_span, mcp_span, qdrant_span
from packages.observability.telemetry import Telemetry, trace_headers

TRACE = "ab" * 16
PARENT = "cd" * 8
HEADER = f"00-{TRACE}-{PARENT}-01"
ENDPOINT = "https://collector.invalid/v1/traces"


@pytest.fixture
def exports(monkeypatch):
    requests = []

    class Collector:
        def __init__(self, host, port, timeout):
            assert host == "collector.invalid"

        def request(self, method, path, body, headers):
            assert (method, path) == ("POST", "/v1/traces")
            assert headers == {"Content-Type": "application/x-protobuf"}
            requests.append(ExportTraceServiceRequest.FromString(body))

        def getresponse(self):
            return SimpleNamespace(status=200)

        def close(self):
            pass

    monkeypatch.setattr(telemetry, "HTTPSConnection", Collector)
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "secret=PRIVATE")
    return requests


def test_waterfall_and_scrape(exports, caplog):
    from apps.worker import celery_app  # noqa: F401

    caplog.set_level("INFO", logger="agenthub.observability")
    app = FastAPI()
    settings = SimpleNamespace(
        otlp_traces_endpoint=ENDPOINT,
        prometheus_enabled=True,
        prometheus_bearer_token=SecretStr("PRIVATE"),
    )
    install_observability(app, settings)
    published = {}

    @app.get("/PRIVATE")
    async def route():
        signals.before_task_publish.send(sender="PRIVATE", headers=published)
        return Response(status_code=202)

    with TestClient(app) as client:
        assert (
            client.get(
                "/PRIVATE?data=PRIVATE",
                headers={
                    "traceparent": HEADER,
                    "tracestate": "secret=PRIVATE",
                    "baggage": "private=PRIVATE",
                },
            ).status_code
            == 202
        )
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
        scrape = client.get("/metrics", headers={"Authorization": "Bearer PRIVATE"})
        assert scrape.status_code == 200
        assert 'agenthub_operations_total{operation="api.request",outcome="ok"} 1.0' in scrape.text
        assert "agenthub_operation_seconds_bucket" in scrape.text
        assert "PRIVATE" not in scrape.text
        assert "/metrics" not in app.openapi()["paths"]
    assert set(published) == {"traceparent"}

    async def work():
        with langgraph_span():
            span = await ProductionTraceSink().start_span("tool.execute", {"prompt": "PRIVATE"})
            with mcp_span():
                with qdrant_span():
                    assert trace_headers()["traceparent"].split("-")[1] == TRACE
            await span.end(attributes={"unknown": "PRIVATE"}, failure_code="PRIVATE")
            await span.end()
            other = await ProductionTraceSink().start_span("PRIVATE")
            await other.end(status="PRIVATE")

    task = SimpleNamespace(request=SimpleNamespace(headers=published))
    instrumentation.init_worker_telemetry(settings)
    try:
        signals.task_prerun.send(sender="PRIVATE", task=task)
        asyncio.run(work())
        signals.task_postrun.send(sender="PRIVATE", task=task, state="SUCCESS")
        assert trace_headers() == {}
    finally:
        instrumentation.shutdown_worker_telemetry()

    assert "PRIVATE" not in str(exports)
    logs = [record.trace_span for record in caplog.records if hasattr(record, "trace_span")]
    assert len(logs) == 2
    assert logs[0]["trace_id"] == TRACE
    assert "PRIVATE" not in str(logs)
    spans = [
        span
        for request in exports
        for resource in request.resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    assert len(spans) == 7
    assert all(span.trace_id.hex() == TRACE for span in spans)
    by_name = {span.name: span for span in spans}
    parent = bytes.fromhex(PARENT)
    for name in (
        "api.request",
        "worker.task",
        "langgraph.run",
        "tool.execute",
        "mcp.call",
        "qdrant.request",
    ):
        assert by_name[name].parent_span_id == parent
        parent = by_name[name].span_id
    assert by_name["other"].parent_span_id == by_name["langgraph.run"].span_id


def test_disabled_and_missing_token():
    for settings in (SimpleNamespace(), SimpleNamespace(prometheus_enabled=True)):
        app = FastAPI()
        install_observability(app, settings)
        with TestClient(app) as client:
            assert client.get("/metrics").status_code == 404
    with mcp_span():
        assert not trace_headers()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://remote.invalid",
        "https://user:PRIVATE@collector.invalid",
        "https://collector.invalid/?key=PRIVATE",
        "https://collector.invalid/PRIVATE",
    ],
)
def test_reject_unsafe_collector(endpoint, caplog):
    assert (
        instrumentation.configured_telemetry(SimpleNamespace(otlp_traces_endpoint=endpoint)) is None
    )
    assert "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_parallel_roots_cleanup_and_exception(exports):
    runtime = Telemetry(endpoint=ENDPOINT, metrics=True)

    async def request():
        with runtime.root("api.request", {"traceparent": "bad"}, SpanKind.SERVER):
            parent = trace_headers()
            with pytest.raises(RuntimeError), mcp_span():
                await asyncio.sleep(0)
                raise RuntimeError("PRIVATE")
            assert trace_headers() == parent
        assert not trace_headers()
        return parent["traceparent"].split("-")[1]

    try:
        assert len(set(await asyncio.gather(request(), request()))) == 2
        assert b'operation="mcp.call",outcome="error"} 2.0' in runtime.scrape()
    finally:
        runtime.close()
    assert "PRIVATE" not in str(exports)


def test_export_failure_isolated(monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise OSError("PRIVATE")

    monkeypatch.setattr(telemetry, "HTTPSConnection", broken)
    runtime = Telemetry(endpoint=ENDPOINT)
    with runtime.root("worker.task", {}, SpanKind.CONSUMER):
        assert trace_headers()
    runtime.close()
    assert "PRIVATE" not in caplog.text


def test_metrics_survive_invalid_collector_and_bound_cardinality(caplog):
    runtime = Telemetry(endpoint="https://PRIVATE@collector.invalid", metrics=True)
    with runtime.root("PRIVATE", {"traceparent": HEADER}, SpanKind.SERVER) as operation:
        assert not trace_headers()
        operation.finish("PRIVATE")
    scrape = runtime.scrape()
    assert b'agenthub_operations_total{operation="other",outcome="error"} 1.0' in scrape
    assert b"PRIVATE" not in scrape
    assert "PRIVATE" not in caplog.text


def test_multiprocess_metrics_are_scoped(tmp_path):
    # The client chooses its storage backend at import time.
    env = dict(os.environ, PROMETHEUS_MULTIPROC_DIR=str(tmp_path))
    common = """
from packages.observability.telemetry import Telemetry, SpanKind
from prometheus_client import Counter
"""
    subprocess.run(
        [
            sys.executable,
            "-c",
            common
            + """
Counter("unrelated_PRIVATE", "PRIVATE").inc()
worker = Telemetry(worker=True, metrics=True)
worker.root("worker.task", {}, SpanKind.CONSUMER).finish()
""",
        ],
        env=env,
        check=True,
    )
    scrape = subprocess.check_output(
        [
            sys.executable,
            "-c",
            common
            + """
print(Telemetry(metrics=True).scrape().decode())
""",
        ],
        env=env,
    )
    assert b'agenthub_operations_total{operation="worker.task",outcome="ok"} 1.0' in scrape
    assert b"PRIVATE" not in scrape
