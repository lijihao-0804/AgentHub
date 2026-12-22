"""Run-local presentation parsing through real admission, model and retry paths."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.events import AgentEventType
from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material
from packages.model_gateway.contracts import (
    ModelMessage,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ModelToolCall,
    ModelUsage,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from tests.unit.test_ce02_context_overflow import _fixture

pytestmark = pytest.mark.asyncio
HEADER = "[[view:lru_cache]]\n"
BODY = "先访问键 1。\n再写入键 3。"
TASK = "question\nTemporary selection instruction."
USAGE = ModelUsage(80, 14, 94, cached_tokens=16)


def _case(mode, raw, *, chunks=None, **options):
    fixture = _fixture(mode=mode)
    graph, state = fixture.graph, fixture.state
    state["messages"] = state["messages"][:3]
    state["turn_transcript"] = [state["messages"][-1]]
    del graph.step  # Restore the real step projection. Stub only the persistence call.
    graph._emit = AsyncMock()
    requests = []
    response = ModelResponse(
        content=raw,
        provider="test",
        model="test-model",
        usage=USAGE if mode == "sync" else None,
        **options,
    )

    class Gateway:
        async def generate_resolved(self, _context, _plan, request):
            requests.append(request)
            return response

        async def stream_resolved(self, _context, _plan, request):
            requests.append(request)
            for chunk in raw if chunks is None else chunks:
                yield ModelStreamEvent(ModelStreamEventType.MESSAGE_DELTA, message_delta=chunk)
            yield ModelStreamEvent(ModelStreamEventType.USAGE, usage=USAGE)
            yield ModelStreamEvent(ModelStreamEventType.COMPLETED, response=response)

    graph.service = SimpleNamespace(
        session_factory=nullcontext,
        model_gateway_factory=lambda _: Gateway(),
        trace_sink=None,
        _append_step=AsyncMock(),
    )
    material = TurnMaterial(graph.run.id, "", model_task=TASK, presentation_choices=("lru_cache",))
    return SimpleNamespace(graph=graph, state=state, material=material, requests=requests)


def _deltas(graph):
    return [
        call.args[1]["delta"]
        for call in graph._emit.await_args_list
        if call.args[0] is AgentEventType.MESSAGE_DELTA
    ]


def _metadata(graph):
    graph.service._append_step.assert_awaited_once()
    call = graph.service._append_step.await_args
    assert call.args[1] == graph.run.id and call.kwargs["kind"] == "MODEL"
    return call.kwargs["safe_metadata"]


@pytest.mark.parametrize("mode", ["stream", "sync"])
async def test_control_line_removed_before_transcript_with_original_usage(mode):
    case = _case(mode, HEADER + BODY)
    with bind_turn_material(case.material):
        result = await case.graph.model(case.state)
    assert case.requests[0].messages[-1].content == TASK
    assert result["messages"][-2].content == "question"
    assert (
        result["messages"][-1] == result["turn_transcript"][-1] == ModelMessage("assistant", BODY)
    )
    assert result["model_response"].content == result["final_output"] == BODY
    assert result["model_response"].usage == USAGE
    assert result["usage_records"][0]["usage"]["total_tokens"] == 94
    assert HEADER not in repr(result) and TASK not in repr(result)
    assert "presentation_v1" not in result
    assert _deltas(case.graph) == (list(BODY) if mode == "stream" else [])
    if mode == "stream":
        case.graph._emit.assert_any_await(
            AgentEventType.USAGE,
            {"input_tokens": 80, "output_tokens": 14, "total_tokens": 94, "cached_tokens": 16},
        )
    metadata = _metadata(case.graph)
    assert case.graph.service._append_step.await_args.kwargs["status"] == "SUCCEEDED"
    assert metadata["presentation_v1"] == "lru_cache"
    assert metadata["output_tokens"] == 14 and metadata["cached_tokens"] == 16
    assert TASK not in repr(metadata) and BODY not in repr(metadata)


@pytest.mark.parametrize("mode", ["stream", "sync"])
@pytest.mark.parametrize("has_material", [False, True])
async def test_plain_turn_and_material_without_choices_never_interpret_header(mode, has_material):
    raw = HEADER + BODY
    case = _case(mode, raw)
    material = TurnMaterial(case.graph.run.id, "notes")
    with bind_turn_material(material) if has_material else nullcontext():
        result = await case.graph.model(case.state)
    assert result["final_output"] == raw
    assert "".join(_deltas(case.graph)) == (raw if mode == "stream" else "")
    assert "presentation_v1" not in _metadata(case.graph)


async def test_final_response_is_authoritative_even_if_stream_suggested_a_view():
    case = _case("stream", "[[view:none]]\n" + BODY, chunks=[HEADER + BODY])
    with bind_turn_material(case.material):
        result = await case.graph.model(case.state)
    assert _deltas(case.graph) == [BODY]
    assert result["final_output"] == BODY
    assert "presentation_v1" not in _metadata(case.graph)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("[[view:none]]\n" + BODY, BODY),
        ("[[view:graph]]\n" + BODY, BODY),
        ("[[view:unknown]]\n" + BODY, BODY),
        ("正文\n" + HEADER, "正文\n" + HEADER),
        ("```\n" + HEADER + "```", "```\n" + HEADER + "```"),
        ("[[vi", "[[vi"),
    ],
)
async def test_only_first_line_can_be_control_and_unfinished_prefix_is_flushed(raw, expected):
    case = _case("stream", raw)
    with bind_turn_material(case.material):
        result = await case.graph.model(case.state)
    assert "".join(_deltas(case.graph)) == result["final_output"] == expected
    assert "presentation_v1" not in _metadata(case.graph)


@pytest.mark.parametrize("mode", ["stream", "sync"])
@pytest.mark.parametrize(
    ("body", "options", "failure"),
    [
        ("", {}, "AGENT_MODEL_EMPTY_RESPONSE"),
        (" \n", {}, "AGENT_MODEL_EMPTY_RESPONSE"),
        (BODY, {"finish_reason": "length"}, "MODEL_OUTPUT_TRUNCATED"),
        (BODY, {"finish_reason": "content_filter"}, None),
        (BODY, {"tool_calls": (ModelToolCall(name="lookup", arguments={}),)}, None),
    ],
)
async def test_no_selection_on_empty_truncated_filtered_or_tool_round(mode, body, options, failure):
    case = _case(mode, HEADER + body, **options)
    with bind_turn_material(case.material):
        result = await case.graph.model(case.state)
    assert result.get("failure_code") == failure
    assert result["messages"][-1].content == body
    assert result["usage_records"][0]["usage"]["output_tokens"] == 14
    assert "presentation_v1" not in _metadata(case.graph)
    if not body:
        assert not case.graph._model_visible_text_emitted and not _deltas(case.graph)
    if options.get("tool_calls"):
        assert result["final_output"] is None
        assert result["model_response"].tool_calls == options["tool_calls"]


async def test_foreign_material_does_not_enable_stream_parser():
    case = _case("stream", HEADER + BODY)
    gateway = case.graph.service.model_gateway_factory(None)
    case.graph.run.id = uuid4()
    with bind_turn_material(case.material):
        await case.graph._stream_model(gateway, case.state, SimpleNamespace())
    assert "".join(_deltas(case.graph)) == HEADER + BODY


@pytest.mark.parametrize("first", ["[[vi", HEADER, HEADER + "可见"])
async def test_overflow_retries_only_before_visible_body_and_restarts_parser(first):
    case = _case("stream", "")
    graph = case.graph
    # The latest exchange stays protected. Only the older one can be compacted.
    case.state["messages"][2:2] = [
        ModelMessage("user", "old"),
        ModelMessage("assistant", "a" * 5000),
        ModelMessage("user", "recent"),
        ModelMessage("assistant", "recent answer"),
    ]
    case.state["history_message_count"] = 4
    graph._recheck_model_context = AsyncMock()
    raw = "[[view:none]]\n" + BODY

    async def stream(_context, _plan, request):
        case.requests.append(request)
        if len(case.requests) == 1:
            yield ModelStreamEvent(ModelStreamEventType.MESSAGE_DELTA, message_delta=first)
            raise ModelGatewayError(
                ModelGatewayErrorCode.MODEL_BAD_RESPONSE, message="context_length_exceeded"
            )
        yield ModelStreamEvent(ModelStreamEventType.MESSAGE_DELTA, message_delta=raw)
        yield ModelStreamEvent(
            ModelStreamEventType.COMPLETED,
            response=ModelResponse(content=raw, provider="test", model="test"),
        )

    graph.service.model_gateway_factory = lambda _: SimpleNamespace(stream_resolved=stream)
    with bind_turn_material(case.material):
        result = await graph.model(case.state)
    assert graph.active_model_stream is None
    metadata = _metadata(graph)
    assert "presentation_v1" not in metadata
    if first.endswith("可见"):
        assert len(case.requests) == 1 and _deltas(graph) == ["可见"]
        assert result["failure_code"] == "MODEL_BAD_RESPONSE"
    else:
        assert len(case.requests) == 2 and _deltas(graph) == [BODY]
        assert len(case.requests[1].messages) < len(case.requests[0].messages)
        assert all(r.messages[-1].content == TASK for r in case.requests)
        assert result["final_output"] == BODY
        assert metadata["emergency_compaction_retry"] is True
