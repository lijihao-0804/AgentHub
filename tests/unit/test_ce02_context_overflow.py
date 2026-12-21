"""Focused CE-02 tests for local counting and bounded overflow recovery."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.context_budget import ApproxTokenEstimator, ModelFamilyTokenEstimator
from packages.agent_runtime.runtime import _AgentRunGraph
from packages.model_gateway.contracts import (
    ModelCapabilities,
    ModelMessage,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelToolCall,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
    RetryPolicy,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode


def test_model_family_estimator_uses_local_encoding_when_family_is_supported(monkeypatch) -> None:
    class Encoder:
        def encode(self, text, *, disallowed_special):
            assert disallowed_special == ()
            return list(range(len(text.split()) + 1))

    registry = pytest.importorskip("tiktoken.registry")
    monkeypatch.setattr(registry, "ENCODINGS", {"o200k_base": Encoder()})

    estimator = ModelFamilyTokenEstimator.for_model("openai", "gpt-4o")

    assert estimator.uses_local_tokenizer is True
    assert estimator.estimate("one two") == 3


def test_model_family_estimator_keeps_provider_neutral_fallback_for_unverified_family() -> None:
    fallback = ApproxTokenEstimator()
    estimator = ModelFamilyTokenEstimator.for_model("deepseek", "deepseek-chat", fallback=fallback)

    assert estimator.uses_local_tokenizer is False
    assert estimator.estimate("dense code: a[b]=c") == fallback.estimate("dense code: a[b]=c")


@dataclass
class _GraphFixture:
    graph: _AgentRunGraph
    state: dict


def _fixture(*, mode: str = "sync") -> _GraphFixture:
    graph = object.__new__(_AgentRunGraph)
    graph.sequence = 0
    graph.mode = mode
    graph.model_round_count = 0
    graph.tool_call_count = 0
    graph.usage_records = []
    graph.pending_finish = None
    graph._cancel_requested_emitted = False
    graph._model_visible_text_emitted = False

    async def step(*_args, **_kwargs):
        return None

    async def emit(*_args, **_kwargs):
        return None

    async def stop_if_requested():
        return None

    graph.step = step
    graph._emit = emit
    graph._stop_if_requested = stop_if_requested

    async def touch(*_args, **_kwargs):
        return None

    graph._touch_admitted_memories = touch
    graph.context = SimpleNamespace(workspace_id=str(uuid4()))
    graph.run = SimpleNamespace(id=uuid4(), agent_version_id=uuid4(), input_text="question")

    profile = ResolvedModelExecutionProfile(
        id=uuid4(),
        workspace_id=uuid4(),
        provider_credential_id=uuid4(),
        provider="test",
        model="test-model",
        temperature=Decimal("0"),
        max_tokens=128,
        timeout_seconds=Decimal("30"),
        capabilities=ModelCapabilities(max_context_tokens=20_000, streaming=mode == "stream"),
    )
    spec = SimpleNamespace(
        model_plan=ResolvedModelExecutionPlan(primary=profile, retry_policy=RetryPolicy()),
        runtime={},
    )
    call_1 = ModelToolCall(name="run_sql", arguments={}, provider_tool_call_id="c1")
    call_2 = ModelToolCall(name="run_sql", arguments={}, provider_tool_call_id="c2")
    messages = [
        ModelMessage(role="system", content="runtime"),
        ModelMessage(role="system", content="system"),
        ModelMessage(role="user", content="question"),
        ModelMessage(role="assistant", tool_calls=(call_1, call_2)),
        ModelMessage(role="tool", name="run_sql", tool_call_id="c1", content="x" * 3_000),
        ModelMessage(role="tool", name="run_sql", tool_call_id="c2", content="y" * 3_000),
    ]
    state = {
        "messages": messages,
        "spec": spec,
        "runtime": {
            "max_steps": 3,
            "context_budget": {
                "reserved_output_tokens": 1,
                "max_retrieval_tokens": 5_000,
                "max_tool_result_tokens": 4_000,
            },
        },
        "tool_definitions": {},
        "model_round_count": 0,
        "usage_records": [],
    }
    return _GraphFixture(graph, state)


@pytest.mark.asyncio
async def test_context_overflow_compacts_once_before_retry_without_executing_tools() -> None:
    fixture = _fixture()
    requests = []

    class Gateway:
        async def generate_resolved(self, _context, _plan, request):
            requests.append(request)
            if len(requests) == 1:
                raise ModelGatewayError(
                    ModelGatewayErrorCode.MODEL_BAD_RESPONSE,
                    message="provider returned context_length_exceeded",
                )
            return ModelResponse(content="done", provider="test", model="test-model")

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    fixture.graph.service = SimpleNamespace(
        session_factory=lambda: Session(),
        model_gateway_factory=lambda _session: Gateway(),
        trace_sink=None,
    )

    result = await fixture.graph.model(fixture.state)

    assert result["final_output"] == "done"
    assert len(requests) == 2
    assert '"micro_compacted":true' not in requests[0].messages[-2].content
    assert requests[1].messages[-2].content != requests[0].messages[-2].content
    assert '"micro_compacted":true' in requests[1].messages[-2].content


@pytest.mark.asyncio
async def test_stream_visible_text_marks_retry_unsafe() -> None:
    fixture = _fixture(mode="stream")

    class StreamGateway:
        def stream_resolved(self, _context, _plan, _request):
            async def events():
                yield ModelStreamEvent(
                    event_type=ModelStreamEventType.MESSAGE_DELTA,
                    message_delta="visible",
                )
                raise ModelGatewayError(
                    ModelGatewayErrorCode.MODEL_BAD_RESPONSE,
                    message="context_length_exceeded",
                )

            return events()

    fixture.graph.service = SimpleNamespace()

    with pytest.raises(ModelGatewayError):
        await fixture.graph._stream_model(
            StreamGateway(),
            fixture.state,
            SimpleNamespace(messages=tuple(fixture.state["messages"])),
        )

    assert fixture.graph._model_visible_text_emitted is True


@pytest.mark.asyncio
async def test_context_overflow_retry_is_bounded_to_one_attempt() -> None:
    fixture = _fixture()
    attempts = 0

    class Gateway:
        async def generate_resolved(self, _context, _plan, _request):
            nonlocal attempts
            attempts += 1
            raise ModelGatewayError(
                ModelGatewayErrorCode.MODEL_BAD_RESPONSE,
                message="context_length_exceeded",
            )

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    fixture.graph.service = SimpleNamespace(
        session_factory=lambda: Session(),
        model_gateway_factory=lambda _session: Gateway(),
        trace_sink=None,
    )

    result = await fixture.graph.model(fixture.state)

    assert attempts == 2
    assert result["failure_code"] == ModelGatewayErrorCode.MODEL_BAD_RESPONSE.value


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("cached", [0, 3712])
async def test_dense_input_calibration_uses_total_usage_even_on_cache_hits(enabled, cached):
    from contextlib import nullcontext
    from unittest.mock import AsyncMock

    from packages.model_gateway.contracts import ModelUsage

    fixture = _fixture()
    graph, state = fixture.graph, fixture.state
    state["runtime"]["token_calibration_enabled"] = enabled
    # Synthetic dense records. The observed prefix cache saves repeated work
    # but cached input still consumes the context window.
    rows = [f'{{"at":{i},"ref":"SYN-{i:04x}","counts":[7,2,0],"x":true}}' for i in range(144)]
    state["messages"] = [
        ModelMessage("system", "Synthetic exercise."),
        ModelMessage("system", "\n".join(rows)),
        ModelMessage("user", "Reply OK."),
    ]
    gateway = AsyncMock(
        return_value=ModelResponse(
            content="OK",
            provider="test",
            model="test-model",
            usage=ModelUsage(3780, 2, 3782, cached_tokens=cached),
        )
    )
    graph.service = SimpleNamespace(
        session_factory=nullcontext,
        model_gateway_factory=lambda _: SimpleNamespace(generate_resolved=gateway),
        trace_sink=None,
    )
    estimates = []
    for _ in range(4):
        estimates.append(graph._admit_context(state).usage.estimated_input_after)
        result = await graph.model(state)
        assert result["final_output"] == "OK"
        assert ("token_calibration_scale" in result) == enabled
        if enabled:
            state["token_calibration_scale"] = result["token_calibration_scale"]
    if enabled:
        assert estimates[0] < estimates[1] < estimates[2] < estimates[3]
        assert abs(estimates[-1] - 3780) < 0.05 * 3780
    else:
        assert len(set(estimates)) == 1
