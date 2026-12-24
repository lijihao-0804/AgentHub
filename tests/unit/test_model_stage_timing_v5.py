"""Synthetic, in-process observations only. No provider, database, or trace backend."""

import asyncio
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.model_gateway.adapters.openai_compatible.streaming import stream_response
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.timing import GatewayTiming, mark, observe
from packages.observability.noop import NoopTraceSpan
from packages.observability.timing import (
    capture_model_stage_timing,
    capture_timings,
    mark_visible_text,
    timed_span,
)
from tests.unit.test_model_gateway_service import FakeRepository, request, setup_chain

pytestmark = pytest.mark.asyncio


async def test_gateway_service_and_native_decoder_share_one_step_without_a_trace_sink():
    class Adapter:
        async def stream(self, profile, credential, request):
            mark("response_headers_ms")
            response = httpx.Response(
                200,
                content=(
                    b'data: {"choices":[{"delta":{"reasoning_content":"private"}}]}\n\n'
                    b'data: {"choices":[{"delta":{"content":"text"},"finish_reason":"stop"}]}\n\n'
                    b"data: [DONE]\n\n"
                ),
            )
            async for event in stream_response(response, profile, credential):
                yield event

    context, profiles, credential = setup_chain()
    gateway = ModelGatewayService(FakeRepository(profiles, [credential]), Adapter())
    with capture_model_stage_timing() as stage:
        events = [event async for event in gateway.stream(context, profiles[0].id, request())]
    assert events[-1].response.content == "text"
    assert set(stage) == {"response_headers_ms", "first_reasoning_ms", "first_content_ms"}
    assert (
        0
        <= stage["response_headers_ms"]
        <= stage["first_reasoning_ms"]
        <= stage["first_content_ms"]
    )


async def test_one_stream_keeps_only_first_events_and_effective_mode():
    sink = AsyncMock()
    with capture_model_stage_timing() as stage:
        timer = GatewayTiming(
            timed_span(sink, "model.generate"),
            time.perf_counter(),
            operation="stream",
            signature="a" * 64,
        )
        timer.begin("native", "low")
        with timer.bind():
            observe("connection_wait_ms", 1)
            observe("response_headers_ms", 2.125)
            observe("first_reasoning_ms", 4)
            observe("first_content_ms", 7)
            observe("first_content_ms", 8)
        await timer.end(
            attributes={
                "attempt_count": 1,
                "provider": "deepseek",
                "model": "deepseek-chat",
                "workspace_id": "private",
                "trace_id": "private",
                "request_id": "private",
                "reasoning_content": "private",
                "content": "private",
                "input_tokens": 3,
            }
        )
    assert stage == {
        "response_headers_ms": 2.125,
        "first_reasoning_ms": 4,
        "first_content_ms": 7,
        "reasoning_mode": "low",
    }
    sink.end.assert_awaited_once()
    assert "stage" not in sink.end.await_args.kwargs["attributes"]


async def test_final_attempt_only_and_outer_evaluation_is_untouched():
    with capture_timings() as outer, capture_model_stage_timing() as stage:
        timer = GatewayTiming(
            timed_span(NoopTraceSpan(), "model.generate"), time.perf_counter(), operation="stream"
        )
        timer.begin("native", "high")
        with timer.bind():
            observe("first_reasoning_ms", 3)
            observe("response_headers_ms", 1)
        await timed_span(NoopTraceSpan(), "model.empty_response").end(
            attributes={"total_tokens": 7, "response_headers_ms": 1}
        )
        timer.begin("native", "off")
        with timer.bind():
            observe("first_content_ms", 12)
        mark_visible_text()
        await timer.end(attributes={"attempt_count": 2, "total_tokens": 9})
    assert stage == {"first_content_ms": 12, "reasoning_mode": "off"}
    assert outer.first_visible_ms is not None
    assert outer.provider_attempt_count == outer.known_usage_count == 2
    assert len(outer.gateway_calls) == outer.model_calls == 1
    stage.clear()
    assert outer.gateway_calls[0]["first_content_ms"] == 12


async def test_no_stream_no_inferred_deltas_and_no_new_trace_attributes():
    sink = AsyncMock()
    data = {
        "operation": "generate",
        "first_reasoning_ms": 7,
        "first_content_ms": 9,
        "response_headers_ms": 0,
        "reasoning_mode": "default",
        "total_ms": 10,
    }
    with capture_model_stage_timing() as stage:
        await timed_span(sink, "model.generate").end(attributes=dict(data))
    assert stage == {"response_headers_ms": 0, "reasoning_mode": "default"}
    sink.end.assert_awaited_once_with(attributes=data, status="ok", failure_code=None)


@pytest.mark.parametrize("bad", [True, -1, 2**63, float("inf"), float("nan"), "3", ["high"]])
async def test_invalid_values_and_unrelated_spans_never_enter_stage(bad):
    sink = NoopTraceSpan()
    with capture_model_stage_timing() as stage:
        assert timed_span(sink, "agent.context_budget") is sink
        await timed_span(sink, "model.generate").end(
            attributes={
                "operation": "stream",
                "response_headers_ms": bad,
                "first_reasoning_ms": bad,
                "first_content_ms": bad,
                "reasoning_mode": bad,
                "run_id": "private",
            }
        )
    assert stage == {}
    assert timed_span(sink, "model.generate") is sink


async def test_missing_ambiguous_and_late_spans_do_not_contaminate_another_step():
    sink = NoopTraceSpan()
    with capture_model_stage_timing() as unfinished:
        late = timed_span(sink, "model.generate")
    with capture_model_stage_timing() as missing:
        await late.end(attributes={"response_headers_ms": 99})
    with capture_model_stage_timing() as ambiguous:
        for duration in (1, 2):
            await timed_span(sink, "model.generate").end(
                attributes={"response_headers_ms": duration}
            )
    assert unfinished == missing == ambiguous == {}


async def test_error_and_retry_have_separate_snapshots_and_do_not_swallow_failure():
    sink = NoopTraceSpan()
    with pytest.raises(TimeoutError), capture_model_stage_timing() as failed:
        await timed_span(sink, "model.generate").end(
            attributes={"response_headers_ms": 5}, status="error", failure_code="MODEL_TIMEOUT"
        )
        raise TimeoutError
    with capture_model_stage_timing() as retried:
        span = timed_span(sink, "model.generate")
        await span.end(attributes={"operation": "stream", "first_content_ms": 9})
        await span.end(attributes={"response_headers_ms": 99})
    assert failed == {"response_headers_ms": 5}
    assert retried == {"first_content_ms": 9}


async def test_parallel_and_nested_steps_with_shared_evaluation_stay_separate():
    async def invoke(index):
        with capture_model_stage_timing() as stage:
            span = timed_span(NoopTraceSpan(), "model.generate")
            await asyncio.sleep(0)
            await span.end(attributes={"response_headers_ms": index})
        return stage

    with capture_timings() as outer, capture_model_stage_timing() as enclosing:
        left, right = await asyncio.gather(invoke(1), invoke(2))
        await timed_span(NoopTraceSpan(), "model.generate").end(
            attributes={"response_headers_ms": 3}
        )
    assert [left, right, enclosing] == [{"response_headers_ms": i} for i in (1, 2, 3)]
    assert len(outer.gateway_calls) == 3
