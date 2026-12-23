"""Local synthetic gateway spans, without network, provider or database setup."""

import asyncio
import json
import logging
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from packages.core.logging.json_logging import JsonFormatter
from packages.model_gateway.adapters.openai_compatible.response import parse_response
from packages.model_gateway.adapters.openai_compatible.streaming import stream_response
from packages.model_gateway.adapters.openai_compatible.usage import pricing_snapshot
from packages.model_gateway.timing import GatewayTiming, mark, observe
from packages.observability.noop import NoopTraceSpan
from packages.observability.safe import ProductionTraceSink, _safe_attributes
from packages.observability.timing import (
    _gateway_fields,
    capture_timings,
    mark_visible_text,
    timed_span,
)


@pytest.mark.asyncio
async def test_gateway_operation_distinguishes_full_message_from_actual_deltas():
    from packages.model_gateway.gateway import ModelGatewayService
    from tests.unit.test_model_gateway_service import FakeRepository, request, setup_chain

    def wire(key):
        return json.dumps(
            {
                "choices": [
                    {
                        key: {"content": "PRIVATE", "reasoning_content": "PRIVATE"},
                        "finish_reason": "length",
                    }
                ]
            }
        ).encode()

    class Adapter:
        async def complete(self, profile, credential, request):
            return parse_response(wire("message"), profile, credential)

        async def stream(self, profile, credential, request):
            response = httpx.Response(
                200, content=b"data: " + wire("delta") + b"\n\ndata: [DONE]\n\n"
            )
            async for event in stream_response(response, profile, credential):
                yield event

    context, profiles, credential = setup_chain()
    gateway = ModelGatewayService(FakeRepository(profiles, [credential]), Adapter())
    with capture_timings() as capture:
        answer = await gateway.generate(context, profiles[0].id, request())
        events = [event async for event in gateway.stream(context, profiles[0].id, request())]
    assert answer.content == events[-1].response.content == "PRIVATE"
    direct, streamed = capture.projection()["gateway_calls"]
    assert direct.get("first_content_ms") is None and direct.get("first_reasoning_ms") is None
    assert direct["operation"] == "generate" and streamed["operation"] == "stream"
    assert 0 <= streamed["first_reasoning_ms"] <= streamed["first_content_ms"]
    assert direct["output_limit_reached"] is streamed["output_limit_reached"] is True
    assert direct["total_ms"] >= 0 and streamed["total_ms"] >= 0
    assert "PRIVATE" not in json.dumps(capture.projection())


@pytest.mark.asyncio
async def test_live_gateway_clock_retains_only_final_attempt_and_separate_server_ttft():
    with capture_timings() as capture:
        span = timed_span(NoopTraceSpan(), "model.generate")
        timer = GatewayTiming(
            span, time.perf_counter(), 2.3, operation="stream", context_ms=4.2, signature="f" * 64
        )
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
    assert row["output_tokens_per_second"] > 0 and row["cached_tokens"] == 0
    assert "estimated_cost" not in row and "currency" not in row
    assert row["status"] == "ok" and row["fallback_used"] is True
    assert (
        row["attempt_count"] == 2 and len(projection["stage_durations_ms"]["model.generate"]) == 1
    )
    assert projection["billing"] == {
        "collection_complete": True,
        "known_usage_count": 1,
        "known_cost_count": 0,
        "provider_attempt_count": 2,
    }
    row.clear()
    assert capture.projection()["gateway_calls"][0]["status"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("attempts", [1, 2])
async def test_native_price_evidence_follows_wire_receipt(streaming, attempts):
    profile = SimpleNamespace(model="deepseek-flash")
    credential = SimpleNamespace(provider="deepseek", base_url=None)
    raw = {
        "choices": [
            {
                "delta" if streaming else "message": {"content": "PRIVATE"},
                "finish_reason": "stop",
                "index": 0,
            }
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "total_tokens": 12,
            "prompt_cache_hit_tokens": 6,
            "prompt_cache_miss_tokens": 4,
        },
    }
    sink = AsyncMock()
    timer = GatewayTiming(sink, time.perf_counter())
    for _ in range(attempts):
        timer.begin("native")
    if streaming:
        wire = httpx.Response(200, content=f"data: {json.dumps(raw)}\n\ndata: [DONE]\n\n")
        events = [
            event async for event in timer.stream(stream_response(wire, profile, credential), 5)
        ]
        result = events[-1].response
    else:
        with timer.bind():
            result = parse_response(json.dumps(raw).encode(), profile, credential)
    assert result.cost_estimate.amount == Decimal("0.00002424")
    await timer.end(
        attributes={
            "attempt_count": attempts,
            "estimated_cost": result.cost_estimate.amount,
            "currency": result.cost_estimate.currency,
        }
    )
    fields = sink.end.await_args.kwargs["attributes"]
    assert "PRIVATE" not in str(fields)
    if attempts == 1:
        assert (
            fields["pricing_signature"]
            == pricing_snapshot(profile, credential)["pricing_signature"]
        )
        assert fields["estimated_cost"] + fields["cache_savings"] == Decimal("0.000036")
    else:
        assert fields["last_attempt_estimated_cost"] == result.cost_estimate.amount
        assert fields["last_attempt_currency"] == "CNY"
        assert fields["last_attempt_cache_savings"] == Decimal("0.00001176")
        assert (
            fields["last_attempt_pricing_signature"]
            == pricing_snapshot(profile, credential)["pricing_signature"]
        )
        assert (
            not {"estimated_cost", "currency", "cache_savings", "pricing_signature"} & fields.keys()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("starts,reported", [(1, None), (1, True), (1, 2), (2, 1)])
async def test_missing_or_contradictory_dispatch_evidence_never_proves_total(starts, reported):
    sink = AsyncMock()
    timer = GatewayTiming(sink, time.perf_counter())
    for _ in range(starts):
        timer.begin("native")
    await timer.end(
        attributes={
            "attempt_count": reported,
            "estimated_cost": Decimal("0.01"),
            "currency": "CNY",
        }
    )
    fields = sink.end.await_args.kwargs["attributes"]
    assert fields["last_attempt_estimated_cost"] == Decimal("0.01")
    assert "estimated_cost" not in fields and "currency" not in fields


@pytest.mark.asyncio
async def test_empty_receipts_do_not_duplicate_calls_or_promote_reasoning():
    with capture_timings() as capture:
        for name in ("tool.execute", "model.empty_response"):
            await timed_span(NoopTraceSpan(), name).end(attributes={"total_tokens": 9})
        await timed_span(NoopTraceSpan(), "model.generate").end(
            status="error",
            failure_code="MODEL_TIMEOUT",
            attributes={
                "operation": "stream",
                "attempt_count": 2,
                "first_reasoning_ms": 7,
                "status": "ok",
            },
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
        "operation": "stream",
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
    assert _gateway_fields(
        {"operation": "stream", "first_content_ms": 0, "first_content": "PRIVATE"}
    ) == {"operation": "stream", "first_content_ms": 0}
    assert _safe_attributes({"first_content_ms": 0, "first_content": "PRIVATE"}) == {}
    for value in ("PRIVATE", "12", False, [], -1, float("nan"), float("inf")):
        assert _safe_attributes({"first_content_ms": value}) == {}
        assert _gateway_fields({"operation": "stream", "first_content_ms": value}) == {
            "operation": "stream"
        }


@pytest.mark.parametrize("operation", [None, "generate", "STREAM", "PRIVATE", ["stream"], True])
def test_non_stream_observations_have_no_incremental_latency(operation):
    fields = _gateway_fields(
        {
            "operation": operation,
            "first_content_ms": 0,
            "first_reasoning_ms": 3,
            "response_headers_ms": 1,
            "output_limit_reached": False,
            "streaming": True,
        }
    )
    assert fields.get("operation") == ("generate" if operation == "generate" else None)
    assert not {"first_content_ms", "first_reasoning_ms", "streaming"} & fields.keys()
    assert fields["response_headers_ms"] == 1 and fields["output_limit_reached"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", [None, "generate", "stream"])
async def test_response_attributes_cannot_forge_stream_operation_or_marks(operation):
    sink = AsyncMock()
    timer = GatewayTiming(sink, time.perf_counter(), operation=operation)
    timer.begin("native")
    await timer.end(
        attributes={"operation": "stream", "first_content_ms": 1, "first_reasoning_ms": 2}
    )
    data = sink.end.await_args.kwargs["attributes"]
    assert data.get("operation") == operation
    assert not {"first_content_ms", "first_reasoning_ms"} & data.keys()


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
