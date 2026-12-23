"""Runtime terminal state and reported usage must agree after a failed answer."""

from decimal import Decimal

import pytest

from packages.agent_runtime.events import AgentEventType
from packages.model_gateway.contracts import (
    CostEstimate,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelToolCallDelta,
    ModelUsage,
)
from packages.model_gateway.errors import (
    EmptyModelResponseError,
    ModelGatewayError,
    ModelGatewayErrorCode,
)
from tests.unit.test_runtime_output_truncation import _state
from tests.unit.test_runtime_rag_evidence_projection import _model_graph

pytestmark = pytest.mark.asyncio


async def _failed_round(gateway, mode):
    graph = _model_graph(request_sink=[])
    graph.mode = mode
    graph.service.model_gateway_factory = lambda _session: gateway
    steps, events = [], []

    async def step(kind, status, metadata):
        if kind == "MODEL":
            steps.append((status, metadata))

    async def emit(kind, data):
        events.append((kind, data))

    graph.step, graph._emit = step, emit
    state = _state(graph)
    result = await graph.model(state)
    terminal = {**state, **result}
    assert graph.after_model(terminal) == "finish"
    await graph.finish(terminal)
    assert graph.pending_finish["status"] == "FAILED"
    assert graph.pending_finish["safe_metadata"]["error_code"] == result["failure_code"]
    assert result.get("final_output") is None
    assert not any(kind == AgentEventType.MESSAGE_COMPLETED for kind, _ in events)
    [(status, metadata)] = steps
    assert status == "FAILED" and metadata["error_code"] == result["failure_code"]
    return result, metadata, events


@pytest.mark.parametrize("mode", ["sync", "stream"])
@pytest.mark.parametrize(
    "body,reason",
    [("", "stop"), (" \n", "stop"), ("", "content_filter"), ("partial", "length")],
)
async def test_failed_completion_keeps_one_receipt_and_model_step_usage(mode, body, reason):
    usage = ModelUsage(10, 3, 13, cached_tokens=4)
    cost = CostEstimate(Decimal("0.0000123"), "USD")

    class Gateway:
        async def generate_resolved(self, *_):
            return ModelResponse(
                body, "fake", "test", finish_reason=reason, usage=usage, cost_estimate=cost
            )

        async def stream_resolved(self, *_):
            yield ModelStreamEvent(ModelStreamEventType.USAGE, usage=usage)
            yield ModelStreamEvent(
                ModelStreamEventType.COMPLETED,
                response=ModelResponse(
                    body, "fake", "test", finish_reason=reason, cost_estimate=cost
                ),
            )

    result, metadata, _ = await _failed_round(Gateway(), mode)
    [receipt] = result["usage_records"]
    assert receipt["usage"] == {
        "input_tokens": 10,
        "output_tokens": 3,
        "total_tokens": 13,
        "cached_tokens": 4,
    }
    assert receipt["cost"] == {"amount": cost.amount, "currency": "USD", "is_estimate": True}
    assert receipt["usage"].items() <= metadata.items()
    assert metadata["cost_amount"] == float(cost.amount)
    assert metadata["cost_currency"] == "USD" and metadata["cost_is_estimate"] is True


async def test_visible_text_then_context_error_never_replays_or_promotes_partial_text():
    calls = []

    class Gateway:
        async def stream_resolved(self, *_):
            calls.append(1)
            yield ModelStreamEvent(ModelStreamEventType.MESSAGE_DELTA, message_delta="partial")
            raise ModelGatewayError(ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED)

    result, metadata, events = await _failed_round(Gateway(), "stream")
    assert calls == [1] and not metadata["emergency_compaction_retry"]
    assert result["usage_records"] == []
    assert [data for kind, data in events if kind == AgentEventType.MESSAGE_DELTA] == [
        {"delta": "partial"}
    ]


@pytest.mark.parametrize("tool", [False, True])
async def test_missing_completion_does_not_promote_fragments_to_answer_or_tool(tool):
    class Gateway:
        async def stream_resolved(self, *_):
            if tool:
                yield ModelStreamEvent(
                    ModelStreamEventType.TOOL_CALL_DELTA,
                    tool_call_delta=ModelToolCallDelta(0, name="lookup", arguments_delta="{"),
                )
            else:
                yield ModelStreamEvent(ModelStreamEventType.MESSAGE_DELTA, message_delta="partial")

    result, metadata, events = await _failed_round(Gateway(), "stream")
    assert not result.get("model_response") and not result["usage_records"]
    assert "total_tokens" not in metadata and "cost_amount" not in metadata
    assert not any(kind == AgentEventType.TOOL_REQUESTED for kind, _ in events)


@pytest.mark.parametrize("reason", ["stop", "length"])
async def test_rejected_gateway_receipt_is_counted_once_without_inventing_cost(reason):
    class Gateway:
        async def generate_resolved(self, *_):
            raise EmptyModelResponseError(
                output_limit_reached=reason == "length",
                response=ModelResponse(
                    "", "fake", "test", finish_reason=reason, usage=ModelUsage(8, 2, 10)
                ),
            )

    result, metadata, _ = await _failed_round(Gateway(), "sync")
    [receipt] = result["usage_records"]
    assert receipt["usage"]["total_tokens"] == metadata["total_tokens"] == 10
    assert receipt["cost"] is None and "cost_amount" not in metadata
