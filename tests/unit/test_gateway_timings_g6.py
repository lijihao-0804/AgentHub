"""Local synthetic gateway spans, without network, provider or database setup."""

import asyncio
import json
import logging
import time
from decimal import Decimal
from unittest.mock import Mock

import pytest

from packages.core.logging.json_logging import JsonFormatter
from packages.model_gateway.timing import GatewayTiming, mark, observe
from packages.observability.noop import NoopTraceSpan
from packages.observability.safe import ProductionTraceSink, _safe_attributes
from packages.observability.timing import capture_timings, mark_visible_text, timed_span


@pytest.mark.asyncio
async def test_live_gateway_clock_retains_only_final_attempt_and_separate_server_ttft():
    with capture_timings() as capture:
        span = timed_span(NoopTraceSpan(), "model.generate")
        timer = GatewayTiming(span, time.perf_counter(), 2.3, context_ms=4.2, signature="f" * 64)
        timer.begin("litellm", "high")
        with timer.bind():
            observe("first_reasoning_ms", 100)
        timer.begin("native", "off")
        with timer.bind():
            observe("connection_wait_ms", 0.0)
            mark("response_headers_ms")
            mark("first_content_ms")
            observe("first_content_ms", 999999)
        await timer.end(
            attributes={
                "provider": "openai-compatible",
                "model": "deepseek-v4.1-flash-1017",
                "attempt_count": 2,
                "fallback_used": True,
                "cached_tokens": 0,
                "input_tokens": 11,
                "output_tokens": 3,
                "total_tokens": 14,
                "estimated_cost": Decimal("0.000046"),
                "currency": "CNY",
            }
        )
        await span.end(attributes={"attempt_count": 4})
        projection = capture.projection()
        assert projection["server_ttft_ms"] is None
        mark_visible_text()
        assert capture.projection()["server_ttft_ms"] is not None
    [row] = projection["gateway_calls"]
    assert row["gateway_signature"] == "f" * 64
    assert row["gateway_adapter"] == "native" and row["reasoning_mode"] == "off"
    assert row["model"] == "deepseek-v4.1-flash-1017"
    assert row["provider"] == "openai-compatible"
    assert row["context_build_ms"] == 4.2 and row["gateway_prepare_ms"] == 2.3
    assert row["connection_wait_ms"] == 0 and row.get("first_reasoning_ms") is None
    assert 0 <= row["response_headers_ms"] <= row["first_content_ms"] <= row["total_ms"]
    assert row["output_tokens_per_second"] > 0 and row["estimated_cost"] == 0.000046
    assert row["currency"] == "CNY" and row["cached_tokens"] == 0
    assert row["status"] == "ok" and row["fallback_used"] is True
    assert (
        row["attempt_count"] == 2 and len(projection["stage_durations_ms"]["model.generate"]) == 1
    )
    assert projection["billing"] == {
        "collection_complete": True,
        "known_usage_count": 1,
        "known_cost_count": 1,
        "provider_attempt_count": 2,
    }
    row.clear()
    assert capture.projection()["gateway_calls"][0]["status"] == "ok"


@pytest.mark.asyncio
async def test_empty_receipts_do_not_duplicate_calls_or_promote_reasoning():
    with capture_timings() as capture:
        for name in ("tool.execute", "model.empty_response"):
            await timed_span(NoopTraceSpan(), name).end(attributes={"total_tokens": 9})
        await timed_span(NoopTraceSpan(), "model.generate").end(
            status="error",
            failure_code="MODEL_TIMEOUT",
            attributes={"attempt_count": 2, "first_reasoning_ms": 7, "status": "ok"},
        )
        await timed_span(NoopTraceSpan(), "model.generate").end(status="cancelled")
    result = capture.projection()
    first, second = result["gateway_calls"]
    assert first["status"] == "error" and first["failure_code"] == "MODEL_TIMEOUT"
    assert first["first_reasoning_ms"] == 7 and first.get("first_content_ms") is None
    assert second["status"] == "cancelled" and second.get("attempt_count") is None
    assert result["billing"]["known_usage_count"] == 1
    assert result["billing"]["provider_attempt_count"] == 2
    assert result["server_ttft_ms"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, True])
async def test_log_and_projection_filter_untrusted_values(active, monkeypatch, caplog):
    operation = Mock() if active else None
    if operation:
        operation.log_fields.return_value = {
            "span": "model.generate",
            "status": "error",
            "trace_id": "a" * 32,
        }
    monkeypatch.setattr("packages.observability.safe.start_operation", lambda _: operation)
    attrs = {
        "model": "https://private.invalid/PRIVATE",
        "provider": "PRIVATE",
        "prompt": "PRIVATE",
        "input": "PRIVATE",
        "gateway_signature": "PRIVATE",
        "gateway_adapter": "PRIVATE",
        "reasoning_mode": ["PRIVATE"],
        "connection_wait_ms": True,
        "response_headers_ms": float("nan"),
        "first_reasoning_ms": -1,
        "total_ms": float("inf"),
        "cached_tokens": 5,
        "input_tokens": 4,
        "attempt_count": 1,
        "first_content_ms": 12.5,
        "output_tokens": 2,
        "estimated_cost": Decimal("0.000011203000000001"),
        "currency": "USD",
        "status": "ok",
        "failure_code": "MODEL_FAILED",
    }
    with (
        capture_timings() as capture,
        caplog.at_level(logging.INFO, logger="agenthub.observability"),
    ):
        span = await ProductionTraceSink().start_span("model.generate", {"body": "PRIVATE"})
        await timed_span(span, "model.generate").end(
            status="error",
            failure_code="MODEL_BAD_RESPONSE",
            attributes=attrs,
        )
    [record] = [r for r in caplog.records if hasattr(r, "trace_span")]
    [call] = capture.projection()["gateway_calls"]
    for row in (call, record.trace_span):
        assert "PRIVATE" not in json.dumps(row, allow_nan=False)
        assert row["first_content_ms"] == 12.5
        assert row["failure_code"] == "MODEL_BAD_RESPONSE" and row["status"] == "error"
        for key in (
            "first_reasoning_ms",
            "cached_tokens",
            "connection_wait_ms",
            "response_headers_ms",
            "total_ms",
        ):
            assert row.get(key) is None
    assert record.trace_span["estimated_cost"] == "0.000011203000000001"
    if active:
        assert record.trace_span["trace_id"] == "a" * 32
    final = json.loads(JsonFormatter().format(record))["trace_span"]
    assert final["output_tokens"] == 2 and final["currency"] == "USD"
    assert final["estimated_cost"] == "0.000011203000000001"


@pytest.mark.asyncio
async def test_concurrent_captures_never_cross_requests():
    async def run(index):
        with capture_timings() as capture:
            await asyncio.sleep(0)
            await timed_span(NoopTraceSpan(), "model.generate").end(
                attributes={"attempt_count": 1, "context_build_ms": index}
            )
            return capture.projection()["gateway_calls"]

    for index, rows in enumerate(await asyncio.gather(run(0), run(1))):
        assert len(rows) == 1 and rows[0]["context_build_ms"] == index


def test_content_exception_accepts_only_exact_numeric_field():
    assert _safe_attributes({"first_content_ms": 0, "first_content": "PRIVATE"}) == {
        "first_content_ms": 0
    }
    for value in ("PRIVATE", "12", False, [], -1, float("nan"), float("inf")):
        assert _safe_attributes({"first_content_ms": value}) == {}


@pytest.mark.asyncio
async def test_tiny_cost_and_rejected_receipt_remain_visible_without_failure_text(caplog):
    with caplog.at_level(logging.INFO, logger="agenthub.observability"):
        span = await ProductionTraceSink().start_span("model.empty_response")
        await span.end(
            attributes={
                "attempt": 1,
                "output_limit_reached": True,
                "estimated_cost": Decimal("2E-7"),
                "currency": "CNY",
                "model": "custom-PRIVATE",
                "provider": "sk-PRIVATE",
            },
            status="error",
            failure_code="MODEL_PRIVATE",
        )
    [record] = [r for r in caplog.records if hasattr(r, "trace_span")]
    assert record.trace_span["output_limit_reached"] is True
    assert record.trace_span["attempt"] == 1
    assert "PRIVATE" not in json.dumps(record.trace_span)
    assert json.loads(JsonFormatter().format(record))["trace_span"]["estimated_cost"] == "0.0000002"


@pytest.mark.asyncio
async def test_missing_or_invalid_estimates_are_never_free():
    with capture_timings() as capture:
        for amount in (None, Decimal("Infinity"), Decimal("-1"), Decimal("1e-999"), True):
            await timed_span(NoopTraceSpan(), "model.generate").end(
                attributes={"attempt_count": 1, "estimated_cost": amount}
            )
    result = capture.projection()
    assert result["billing"]["known_cost_count"] == 0
    assert all(call.get("estimated_cost") is None for call in result["gateway_calls"])
