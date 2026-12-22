"""Prove first-body delivery by blocking the provider, not by timing the network."""

import asyncio
from contextlib import aclosing
from dataclasses import replace
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from packages.agent_runtime.events import AgentEventEmitter, AgentEventType
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.streaming.event_store import RunEventRecorder
from packages.agent_runtime.streaming.stream_hub import RunStreamHub
from packages.agent_runtime.turn_material import (
    TurnMaterial,
    bind_turn_material,
    current_turn_material,
)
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
from tests.unit.test_coach_presentation_inference import HEADER, _case, _deltas, _metadata

pytestmark = pytest.mark.asyncio
UI = ("interactive_v1",)
CONTROL = '[[ui:{"v":1,"blocks":[]}]]\r\n'


@pytest.mark.parametrize(
    ("choices", "redact", "header"),
    [
        pytest.param((), False, "", id="plain"),
        pytest.param(UI, False, "", id="interactive-prose"),
        pytest.param(UI, False, CONTROL, id="interactive-control"),
        pytest.param((), True, CONTROL, id="text-only-veto"),
        pytest.param(("lru_cache",), False, HEADER, id="template"),
    ],
)
async def test_subscriber_sees_first_body_before_second_chunk_or_completion(
    choices, redact, header, record_property
):
    first = "先"
    case = _case("stream", header + "先看终稿", chunks=[*header, first, "看草稿"])
    graph = case.graph
    material = replace(case.material, presentation_choices=choices, redact_interactive=redact)
    # Restore the real emitter, persistence decision, bounded source and hub.
    del graph._emit
    graph.event_recorder = None
    graph.event_queue = asyncio.Queue(maxsize=256)
    recorder = RunEventRecorder(
        None, workspace_id=UUID(graph.context.workspace_id), run_id=graph.run.id
    )
    recorder._flush = AsyncMock()
    graph.emitter = AgentEventEmitter(
        run_id=str(graph.run.id),
        agent_version_id=str(graph.run.agent_version_id),
        before_publish=recorder.arecord,
    )
    hub = RunStreamHub(
        run_id=graph.run.id, source=graph.event_queue, abort=AsyncMock(), grace_seconds=None
    )
    gateway = graph.service.model_gateway_factory(None)
    upstream = gateway.stream_resolved
    release = asyncio.Event()
    sent = None

    async def gated(*args):
        nonlocal sent
        async with aclosing(upstream(*args)) as source:
            async for event in source:
                if event.message_delta == first:
                    assert not graph._model_visible_text_emitted
                    sent = perf_counter()
                    yield event
                    await release.wait()
                else:
                    yield event

    gateway.stream_resolved = gated
    graph.service.model_gateway_factory = lambda _: gateway

    async def produce():
        try:
            with bind_turn_material(material):
                return await graph.model(case.state)
        finally:
            await graph.event_queue.put(None)

    hub.start()
    deltas = []
    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
        producer = tasks.create_task(produce())
        async with aclosing(hub.subscribe()) as subscription:
            async for event in subscription:
                if event.type is AgentEventType.MESSAGE_DELTA:
                    if not deltas:
                        assert sent is not None and not producer.done()
                        record_property("first_body_to_hub_ms", (perf_counter() - sent) * 1000)
                        assert event.payload["delta"] == first
                        assert graph._model_visible_text_emitted
                        release.set()
                    deltas.append(event.payload["delta"])
    await hub.wait_closed()
    assert deltas == [first, "看草稿"]
    result = producer.result()
    assert result["final_output"] == result["turn_transcript"][-1].content == "先看终稿"
    assert graph.active_model_stream is None
    assert len(case.requests) == 1
    assert case.requests[0].prefer_immediate_text is False
    persisted = [call.args[0][0].type for call in recorder._flush.await_args_list]
    assert AgentEventType.MESSAGE_DELTA not in persisted
    assert persisted[-1] is AgentEventType.MESSAGE_COMPLETED


@pytest.mark.parametrize("pilot", [False, True])
async def test_only_pilot_reservation_forces_generation_and_one_filtered_delta(pilot):
    case = _case("stream", HEADER + "回答")
    graph = case.graph
    prepared = graph.service.model_gateway_factory(None)
    gateway = Mock(spec=ModelGatewayService)
    gateway.attempt_budget = None
    gateway.prepare_resolved = AsyncMock(return_value=prepared)
    graph.execution_owner_token = None
    reservation = SimpleNamespace(record_response=AsyncMock()) if pilot else None
    graph.service.run_governance = SimpleNamespace(
        pilot_attempt=AsyncMock(return_value=reservation)
    )
    graph.service.model_gateway_factory = lambda _: gateway
    with bind_turn_material(case.material):
        result = await graph.model(case.state)
    operation = gateway.prepare_resolved.await_args.kwargs["operation"]
    assert operation == ("generate" if pilot else "stream")
    assert _deltas(graph) == (["回答"] if pilot else ["回", "答"])
    assert result["final_output"] == "回答"
    assert _metadata(graph)["presentation_v1"] == "lru_cache"
    assert len(case.requests) == 1
    if pilot:
        reservation.record_response.assert_awaited_once()


@pytest.mark.parametrize("table", [False, True])
async def test_unverified_evidence_and_table_candidates_remain_buffered(table):
    case = _case("stream", "candidate")
    graph = case.graph
    if table:
        graph.run.input_text = "只输出表格，不要解释。"
        case.state["runtime"]["analysis_answer_policy"] = "grounded_table_v2"
        assert graph._wants_warehouse_table(case.state)
    response = await graph._stream_model(
        graph.service.model_gateway_factory(None),
        case.state,
        SimpleNamespace(),
        buffer_text=not table,
    )
    assert response.content == "candidate"
    assert not _deltas(graph) and not graph._model_visible_text_emitted


def _plain(mode="stream", *, redact=False):
    case = _case(mode, (CONTROL if redact else "") + "回答")
    graph = case.graph
    graph.context.execution_origin = "API"
    graph.run = AgentRun(
        id=graph.run.id,
        workspace_id=UUID(graph.context.workspace_id),
        agent_version_id=graph.run.agent_version_id,
        input_text=graph.run.input_text,
        is_evaluation=False,
    )
    case.material = TurnMaterial(
        graph.run.id,
        "",
        model_task="question",
        redact_interactive=redact,
        prefer_immediate_text=True,
    )
    return case


@pytest.mark.parametrize("value", [None, 0, 1, "true", [], {}])
async def test_immediate_flag_requires_exact_bool(value):
    with pytest.raises(AgentHubError) as exc:
        TurnMaterial(uuid4(), "", model_task="question", prefer_immediate_text=value)
    assert exc.value.code == "TURN_MATERIAL_INVALID"


@pytest.mark.parametrize(
    "extra",
    [
        {"text": "notes"},
        {"text": " "},
        {"presentation_choices": UI},
        {"presentation_choices": ("lru_cache",)},
        {"view_problem_id": 146},
        {"requested_view": "{}"},
        {"presentation_choices": UI, "view_problem_id": 146, "requested_view": "{}"},
    ],
)
async def test_immediate_flag_cannot_carry_material_or_display(extra):
    with pytest.raises(AgentHubError) as exc:
        replace(_plain().material, **extra)
    assert exc.value.code == "TURN_MATERIAL_INVALID"


@pytest.mark.parametrize("redact", [False, True])
async def test_immediate_is_task_local_and_preserves_plain_stream(redact):
    opted = _plain(redact=redact)
    implicit = _plain()
    unbound = _plain()
    default = TurnMaterial(implicit.graph.run.id, "", model_task="question")
    assert default.prefer_immediate_text is False
    async with asyncio.TaskGroup() as group:
        with bind_turn_material(opted.material):
            task = group.create_task(opted.graph.model(opted.state))
            with bind_turn_material(default):
                group.create_task(implicit.graph.model(implicit.state))
            assert current_turn_material() is opted.material
        assert current_turn_material() is None
        group.create_task(unbound.graph.model(unbound.state))
    assert [c.requests[0].prefer_immediate_text for c in (opted, implicit, unbound)] == [
        True,
        False,
        False,
    ]
    assert task.result()["final_output"] == "".join(_deltas(opted.graph)) == "回答"
    assert "prefer_immediate_text" not in repr(task.result())
    assert "prefer_immediate_text" not in _metadata(opted.graph)


async def test_foreign_immediate_material_rejected_before_gateway():
    other = _plain()
    case = _plain()
    with bind_turn_material(other.material):
        result = await case.graph.model(case.state)
    assert result["failure_code"] == "TURN_MATERIAL_INVALID"
    assert not case.requests


@pytest.mark.parametrize("pilot", [False, True])
async def test_immediate_decided_after_pilot_before_gateway_preparation(pilot):
    case = _plain()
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
    assert prepared.args[2].prefer_immediate_text is (not pilot)
    assert case.requests == [prepared.args[2]]


@pytest.mark.parametrize("reason", ["sync", "experiment", "tools"])
async def test_non_plain_dispatch_never_activates_immediate(reason):
    case = _plain("sync" if reason == "sync" else "stream")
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
    with bind_turn_material(case.material):
        await case.graph.model(case.state)
    assert len(case.requests) == 1
    assert case.requests[0].prefer_immediate_text is False
    assert bool(case.requests[0].tools) == (reason == "tools")


async def test_immediate_gate_rejects_evaluation_selectors_and_identity_drift():
    case = _plain()
    graph = case.graph
    request = ModelRequest(messages=tuple(case.state["messages"]))

    def allowed(candidate=request, *, selector=False, experiment=False):
        return graph._prefer_immediate_text(
            case.state, candidate, stream=True, selector=selector, experiment=experiment
        )

    assert not allowed()
    with bind_turn_material(case.material):
        assert allowed()
        assert not allowed(selector=True)
        assert not allowed(experiment=True)
        assert not allowed(replace(request, tools=(ModelToolDefinition("lookup", {}),)))
        for capability in ("tool_calling", "structured_output"):
            required = CapabilityRequirements(required=frozenset({capability}))
            assert not allowed(replace(request, required_capabilities=required))
        for message in (
            ModelMessage("tool", content="result", tool_call_id="call"),
            ModelMessage("assistant", tool_calls=(ModelToolCall("lookup", {}),)),
        ):
            assert not allowed(replace(request, messages=(message, *request.messages)))
        assert not allowed(replace(request, response_schema=StructuredOutputSchema("result", {})))
        assert not allowed(
            replace(request, request_mode=AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING)
        )
        graph.context.execution_origin = "EVALUATION"
        assert not allowed()
        graph.context.execution_origin = "API"
        graph.run.is_evaluation = True
        assert not allowed()
        graph.run.is_evaluation = None
        assert not allowed()
        graph.run.is_evaluation = False
        case.state["run_id"] = str(uuid4())
        assert not allowed()
        del case.state["run_id"]
        graph.run.id = uuid4()
        assert not allowed()


@pytest.mark.parametrize("activate", [False, True])
async def test_compaction_retry_keeps_only_explicit_plain_opt_in(activate):
    case = _plain()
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
            raise ModelGatewayError(
                ModelGatewayErrorCode.MODEL_BAD_RESPONSE, message="context_length_exceeded"
            )
        async for event in upstream(context, plan, request):
            yield event

    gateway.stream_resolved = stream
    graph.service.model_gateway_factory = lambda _: gateway
    with bind_turn_material(replace(case.material, prefer_immediate_text=activate)):
        result = await graph.model(case.state)
    assert [request.prefer_immediate_text for request in case.requests] == [activate, activate]
    assert result["final_output"] == "回答"
