"""Prove first-body delivery by blocking the provider, not by timing the network."""

import asyncio
from contextlib import aclosing
from dataclasses import replace
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from packages.agent_runtime.events import AgentEventEmitter, AgentEventType
from packages.agent_runtime.streaming.event_store import RunEventRecorder
from packages.agent_runtime.streaming.stream_hub import RunStreamHub
from packages.agent_runtime.turn_material import bind_turn_material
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
