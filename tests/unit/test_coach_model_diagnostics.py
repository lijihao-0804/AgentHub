"""Check production step projection, including the gate on a missing visible answer."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.runtime_projection import _safe_step_metadata
from packages.agent_runtime.turn_material import bind_turn_material
from packages.model_gateway.errors import EmptyModelResponseError
from packages.observability.timing import capture_timings, timed_span
from tests.unit.test_coach_interactive_d2 import RAW, UI
from tests.unit.test_coach_presentation_inference import _case, _deltas, _metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [True, False])
async def test_empty_gateway_attempt_keeps_bounded_observations_without_content(limit):
    case = _case("stream", "")
    gateway = case.graph.service.model_gateway_factory(None)

    async def empty(*args):
        span = timed_span(AsyncMock(), "model.generate")
        await span.end(
            attributes={
                "operation": "stream",
                "first_reasoning_ms": 38.0,
                "response_headers_ms": 29.5,
                "reasoning_mode": "high",
                "attempt_count": 1,
                "prompt": "SENSITIVE",
            },
            status="error",
            failure_code="MODEL_BAD_RESPONSE",
        )
        raise EmptyModelResponseError(output_limit_reached=limit)
        yield

    gateway.stream_resolved = empty
    case.graph.service.model_gateway_factory = lambda _: gateway
    with bind_turn_material(replace(case.material, presentation_choices=UI)):
        result = await case.graph.model(case.state)
    info = _metadata(case.graph)
    assert info["empty_reason"] == "GATEWAY_EMPTY"
    assert info["first_reasoning_ms"] == 38
    assert info.get("output_limit_reached") is (True if limit else None)
    assert "first_content_ms" not in info and "SENSITIVE" not in repr(info)
    assert result["failure_code"] == "MODEL_BAD_RESPONSE"
    assert not _deltas(case.graph)
    assert _safe_step_metadata({"output_limit_reached": True}) == {}
    assert _safe_step_metadata({"empty_reason": "GATEWAY_EMPTY", "output_limit_reached": 1}) == {
        "empty_reason": "GATEWAY_EMPTY"
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("[[ui:" + RAW + "]]\n", "no_body"),
        ('[[ui:{"private":"PRIVATE', "incomplete"),
        ("[[ui:" + RAW + "]]\n可见正文。", None),
    ],
)
@pytest.mark.asyncio
async def test_only_matching_turn_gets_scalar_gateway_observations(raw, expected):
    case = _case("stream", raw)
    gateway = case.graph.service.model_gateway_factory(None)
    stream = gateway.stream_resolved

    async def measured(*args):
        span = timed_span(AsyncMock(), "model.generate")
        async for event in stream(*args):
            yield event
        await span.end(
            attributes={
                "operation": "stream",
                "first_reasoning_ms": 23.0,
                "first_content_ms": 750.0,
                "response_headers_ms": 21.1234,
                "reasoning_mode": "low",
                "attempt_count": 1,
                "input_tokens": 3,
                "content": "PRIVATE",
            }
        )

    gateway.stream_resolved = measured
    case.graph.service.model_gateway_factory = lambda _: gateway
    with (
        capture_timings() as external,
        bind_turn_material(replace(case.material, presentation_choices=UI)),
    ):
        result = await case.graph.model(case.state)
    metadata = _metadata(case.graph)
    assert len(case.requests) == external.model_calls == 1
    assert metadata["first_content_ms"] == 750
    assert metadata["first_reasoning_ms"] == 23
    assert metadata["response_headers_ms"] == 21.123
    assert metadata["reasoning_mode"] == "low"
    assert metadata.get("control_diagnostic") == expected
    assert "PRIVATE" not in repr((metadata, result, external.projection()))
    if expected:
        assert metadata["empty_reason"] == "CONTROL_NO_BODY"
        assert result["failure_code"] == "AGENT_MODEL_EMPTY_RESPONSE"
        assert not _deltas(case.graph)
    else:
        assert result["final_output"] == "".join(_deltas(case.graph)) == "可见正文。"


@pytest.mark.parametrize("bad", [True, "HIGH", 2**63, -1, float("nan"), float("inf"), [], {}])
def test_step_does_not_persist_arbitrary_timing_or_control_values(bad):
    assert (
        _safe_step_metadata(
            {
                "response_headers_ms": bad,
                "first_reasoning_ms": bad,
                "first_content_ms": bad,
                "reasoning_mode": bad,
                "control_diagnostic": "other",
            }
        )
        == {}
    )
    assert _safe_step_metadata({"control_diagnostic": bad, "empty_reason": "CONTROL_NO_BODY"}) == {
        "empty_reason": "CONTROL_NO_BODY"
    }
