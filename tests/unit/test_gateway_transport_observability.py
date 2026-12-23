"""Transport evidence is optional, bounded and shared by model spans and case metrics."""

import json
import logging

import pytest

from packages.core.logging.json_logging import JsonFormatter
from packages.observability.safe import ProductionTraceSink, _safe_attributes
from packages.observability.timing import capture_timings, timed_span


def _formatted(fields, name="model.generate"):
    record = logging.makeLogRecord(
        {"msg": "agenthub_trace_span", "trace_span": {"span": name, **fields}}
    )
    return json.loads(JsonFormatter().format(record))["trace_span"]


@pytest.mark.parametrize("reuse", [False, True])
@pytest.mark.parametrize("failure", ["timeout", "protocol"])
@pytest.mark.parametrize("name", ["model.generate", "model.empty_response"])
def test_transport_fields_are_strictly_scoped_to_model_logs(name, reuse, failure):
    attrs = {
        "connection_reused": reuse,
        "transport_failure": failure,
        "fallback_used": False,
        "output_limit_reached": True,
        "attempt_count": 1,
    }
    result = _formatted({**attrs, "exception": "PRIVATE", "body": "PRIVATE"}, name)
    assert result["connection_reused"] is reuse
    assert {key: result[key] for key in attrs} == attrs
    assert "PRIVATE" not in json.dumps(result)
    unrelated = _formatted(attrs, "tool.execute")
    assert "connection_reused" not in unrelated and "transport_failure" not in unrelated


class _Label(str):
    pass


@pytest.mark.parametrize(
    "attrs",
    [
        {},
        {"connection_reused": None, "transport_failure": None},
        {"connection_reused": 0, "transport_failure": "TIMEOUT"},
        {"connection_reused": 1, "transport_failure": "protocol: PRIVATE"},
        {"connection_reused": "false", "transport_failure": _Label("timeout")},
        {"connection_reused": [], "transport_failure": {"message": "PRIVATE"}},
        {"connection_reused": "true", "transport_failure": "network"},
    ],
)
@pytest.mark.asyncio
async def test_invalid_or_unknown_transport_evidence_is_absent(attrs, caplog):
    assert _formatted(attrs) == {"span": "model.generate"}
    assert _safe_attributes(attrs) == {}
    logged, metric = await _record(attrs, caplog)
    for row in (logged, metric):
        assert "connection_reused" not in row
        assert "transport_failure" not in row


async def _record(attrs, caplog):
    with caplog.at_level(logging.INFO, logger="agenthub.observability"), capture_timings() as data:
        span = await ProductionTraceSink().start_span("model.generate")
        await timed_span(span, "model.generate").end(
            attributes={"operation": "stream", "attempt_count": 1, "body": "PRIVATE", **attrs},
            status="error" if "transport_failure" in attrs else "ok",
        )
    [record] = [r for r in caplog.records if r.msg == "agenthub_trace_span"]
    [call] = data.projection()["gateway_calls"]
    assert "PRIVATE" not in json.dumps([record.trace_span, call])
    return record.trace_span, call


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "attrs",
    [
        {"connection_reused": False},
        {"connection_reused": True, "transport_failure": "protocol"},
        {"transport_failure": "timeout"},
    ],
)
async def test_observed_transport_fields_survive_without_inference(attrs, caplog):
    logged, metric = await _record(attrs, caplog)
    for row in (logged, _formatted(logged), metric):
        assert row["attempt_count"] == 1
        assert row["operation"] == "stream"
        assert {k: row[k] for k in ("connection_reused", "transport_failure") if k in row} == attrs
        if "connection_reused" in attrs:
            assert row["connection_reused"] is attrs["connection_reused"]
