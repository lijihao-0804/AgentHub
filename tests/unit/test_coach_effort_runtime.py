"""Synthetic Coach dispatch through the runtime with an in-memory gateway."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.agent_runtime.turn_material import TurnMaterial, bind_turn_material
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    CapabilityRequirements,
    ModelMessage,
    ModelRequest,
    ModelToolCall,
    ModelToolDefinition,
    StructuredOutputSchema,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from tests.unit.test_coach_presentation_inference import _deltas, _metadata
from tests.unit.test_coach_stream_runtime_v4 import _plain


def _balanced(mode="stream", *, redact=False):
    case = _plain(mode, redact=redact)
    case.material = replace(case.material, prefer_immediate_text=False, prefer_balanced_text=True)
    return case


@pytest.mark.parametrize("value", [None, 0, 1, "true", [], {}])
def test_strict_boolean(value):
    with pytest.raises(AgentHubError, match="Turn material") as exc:
        TurnMaterial(uuid4(), "", model_task="task", prefer_balanced_text=value)
    assert exc.value.code == "TURN_MATERIAL_INVALID"
    with pytest.raises(TypeError, match="prefer_balanced_text"):
        ModelRequest(messages=(), prefer_balanced_text=value)


@pytest.mark.parametrize(
    "extra",
    [
        {"prefer_immediate_text": True},
        {"text": "notes"},
        {"text": " "},
        {"model_task": None},
        {"presentation_choices": ("interactive_v1",)},
        {"presentation_choices": ("lru_cache",)},
        {"view_problem_id": 1},
        {"requested_view": "{}"},
    ],
)
def test_balanced_requires_standalone_task(extra):
    material = _balanced().material
    with pytest.raises(AgentHubError) as exc:
        replace(material, **extra)
    assert exc.value.code == "TURN_MATERIAL_INVALID"


def test_request_mutual_exclusion_and_default():
    request = ModelRequest(messages=())
    assert request.prefer_balanced_text is False
    assert TurnMaterial(uuid4(), "", model_task="task").prefer_balanced_text is False
    with pytest.raises(ValueError):
        replace(request, prefer_immediate_text=True, prefer_balanced_text=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("redact", [False, True])
async def test_balanced_is_task_local_and_does_not_change_immediate_boolean(redact):
    balanced, immediate, unbound = _balanced(redact=redact), _plain(), _plain()
    graph = balanced.graph
    async with asyncio.TaskGroup() as group:
        with bind_turn_material(balanced.material):
            assert (
                graph._prefer_immediate_text(
                    balanced.state,
                    ModelRequest(messages=()),
                    stream=True,
                    selector=False,
                    experiment=False,
                )
                is False
            )
            task = group.create_task(graph.model(balanced.state))
        with bind_turn_material(immediate.material):
            group.create_task(immediate.graph.model(immediate.state))
        group.create_task(unbound.graph.model(unbound.state))
    assert [
        (c.requests[0].prefer_immediate_text, c.requests[0].prefer_balanced_text)
        for c in (balanced, immediate, unbound)
    ] == [(False, True), (True, False), (False, False)]
    assert task.result()["final_output"] == "".join(_deltas(graph)) == "回答"
    assert "prefer_balanced_text" not in repr((balanced.material, task.result(), _metadata(graph)))


def test_balanced_rechecks_run_and_request_shape():
    case = _balanced()
    graph = case.graph
    request = ModelRequest(messages=tuple(case.state["messages"]))

    def selected(candidate=request, *, selector=False, experiment=False):
        return graph._text_preference(
            case.state, candidate, stream=True, selector=selector, experiment=experiment
        )

    assert selected() is None
    with bind_turn_material(case.material):
        assert selected() == "balanced"
        assert selected(selector=True) is None
        assert selected(experiment=True) is None
        for cap in ("structured_output", "tool_calling"):
            required = CapabilityRequirements(required=frozenset({cap}))
            assert selected(replace(request, required_capabilities=required)) is None
        for change in (
            {"tools": (ModelToolDefinition("lookup", {}),)},
            {"messages": (ModelMessage("tool", "result", tool_call_id="call"),)},
            {"messages": (ModelMessage("assistant", tool_calls=(ModelToolCall("lookup", {}),)),)},
            {"response_schema": StructuredOutputSchema("output", {})},
            {"request_mode": AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING},
        ):
            assert selected(replace(request, **change)) is None
        graph.context.execution_origin = "EVALUATION"
        assert selected() is None
        graph.context.execution_origin = "API"
        for value in (True, None):
            graph.run.is_evaluation = value
            assert selected() is None
        graph.run.is_evaluation = False
        case.state["run_id"] = str(uuid4())
        assert selected() is None
        del case.state["run_id"]
        graph.run.id = uuid4()
        assert selected() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["sync", "experiment", "tools", "foreign"])
async def test_ineligible_dispatch(reason):
    case = _balanced("sync" if reason == "sync" else "stream")
    if reason == "experiment":
        gateway = case.graph.service.model_gateway_factory(None)
        gateway.attempt_budget = SimpleNamespace(record_response=AsyncMock())
        case.graph.service.model_gateway_factory = lambda _: gateway
    if reason == "tools":
        case.state["tool_definitions"] = {
            "lookup": SimpleNamespace(
                identity="lookup", source_kind=None, description="lookup", input_schema={}
            )
        }
    with bind_turn_material(_balanced().material if reason == "foreign" else case.material):
        result = await case.graph.model(case.state)
    if reason == "foreign":
        assert result["failure_code"] == "TURN_MATERIAL_INVALID" and not case.requests
    else:
        assert len(case.requests) == 1
        assert not case.requests[0].prefer_balanced_text
        assert not case.requests[0].prefer_immediate_text


@pytest.mark.asyncio
@pytest.mark.parametrize("pilot", [False, True])
async def test_decision_precedes_prepare_but_follows_pilot(pilot):
    case = _balanced()
    graph = case.graph
    gateway = Mock(spec=ModelGatewayService)
    gateway.attempt_budget = None
    gateway.prepare_resolved = AsyncMock(return_value=graph.service.model_gateway_factory(None))
    graph.service.model_gateway_factory = lambda _: gateway
    graph.execution_owner_token = None
    graph.service.run_governance = SimpleNamespace(
        pilot_attempt=AsyncMock(
            return_value=SimpleNamespace(record_response=AsyncMock()) if pilot else None
        )
    )
    with bind_turn_material(case.material):
        await graph.model(case.state)
    prepared = gateway.prepare_resolved.await_args
    assert prepared.kwargs["operation"] == ("generate" if pilot else "stream")
    assert prepared.args[2].prefer_balanced_text is (not pilot)
    assert case.requests == [prepared.args[2]]


@pytest.mark.asyncio
@pytest.mark.parametrize("balanced", [True, False])
@pytest.mark.parametrize("revoke", [True, False])
async def test_compaction_rechecks_original_preference(balanced, revoke):
    case = _balanced() if balanced else _plain()
    graph = case.graph
    case.state["messages"][2:2] = [
        ModelMessage("user", "old"),
        ModelMessage("assistant", "a" * 5000),
        ModelMessage("user", "recent"),
        ModelMessage("assistant", "recent answer"),
    ]
    case.state["history_message_count"] = 4
    graph._recheck_model_context = AsyncMock()
    gateway = graph.service.model_gateway_factory(None)
    upstream = gateway.stream_resolved

    async def stream(context, plan, request):
        if not case.requests:
            case.requests.append(request)
            if revoke:
                graph.context.execution_origin = "EVALUATION"
            raise ModelGatewayError(
                ModelGatewayErrorCode.MODEL_BAD_RESPONSE, message="context_length_exceeded"
            )
        async for event in upstream(context, plan, request):
            yield event

    gateway.stream_resolved = stream
    graph.service.model_gateway_factory = lambda _: gateway
    with bind_turn_material(case.material):
        result = await graph.model(case.state)
    initial = (not balanced, balanced)
    assert [(r.prefer_immediate_text, r.prefer_balanced_text) for r in case.requests] == [
        initial,
        (False, False) if revoke else initial,
    ]
    assert result["final_output"] == "回答"
