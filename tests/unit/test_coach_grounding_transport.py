"""Transport checks for ephemeral Coach evidence. No provider or stored questions."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api.coach_input import CoachTurn
from apps.api.coach_verification import exact_answer_task
from packages.agent_runtime import runtime_graph_history
from packages.agent_runtime.frozen import verified_agent_spec
from packages.agent_runtime.runtime_projection import (
    _RUNTIME_POLICY,
    DEFAULT_THREAD_CONTEXT_MAX_TURNS,
)
from packages.agent_runtime.turn_material import (
    TurnMaterial,
    bind_turn_material,
    current_turn_material,
)
from packages.model_gateway.contracts import ModelMessage
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.observability import NoopTraceSink
from scripts.coach_budget_publish import TARGET_TOKENS
from scripts.coach_publish import COACH_SYSTEM_PROMPT
from tests.unit.test_coach_presentation_inference import _deltas, _metadata
from tests.unit.test_coach_release_boundary_g9 import releases as releases
from tests.unit.test_coach_stream_runtime_v4 import _plain


def _grounded(index, history, release):
    case = _plain(redact=True)
    graph, state = case.graph, case.state
    turn = CoachTurn(input_text=f"计算 ({index + 41}+7)*13", client_token=uuid4().hex)
    task = exact_answer_task(turn)
    assert task and "以下为核对资料" in task
    graph.run.input_text = turn.input_text
    graph.service.trace_sink = NoopTraceSink()
    state["spec"] = replace(verified_agent_spec(release), system_prompt=COACH_SYSTEM_PROMPT)
    state["runtime"] = state["spec"].runtime
    user = ModelMessage("user", turn.input_text)
    state["messages"] = [
        ModelMessage("system", _RUNTIME_POLICY),
        ModelMessage("system", COACH_SYSTEM_PROMPT),
        *history,
        user,
    ]
    state["history_message_count"] = len(history)
    state["turn_transcript"] = [user]
    case.material = TurnMaterial(graph.run.id, "", model_task=task, redact_interactive=True)
    return case


@pytest.mark.asyncio
async def test_concurrent_grounding_survives_stream_retry_but_not_state(monkeypatch, releases):
    owned = AsyncMock()
    monkeypatch.setattr(runtime_graph_history, "require_owned_sources", owned)
    parties = 8
    barrier = asyncio.Barrier(parties)

    async def run(index):
        history = [
            ModelMessage("user", "old"),
            ModelMessage("assistant", "甲" * 4000),
            ModelMessage("user", "recent"),
            ModelMessage("assistant", "recent answer"),
        ]
        case = _grounded(index, history, releases[-1])
        graph, state = case.graph, case.state
        ids = [uuid4(), uuid4()]

        async def read_history(workspace_id, *, source_ids):
            assert workspace_id == graph.run.workspace_id
            source_ids.extend(ids)
            return history, None

        graph._thread_history = read_history
        gateway = graph.service.model_gateway_factory(None)
        upstream = gateway.stream_resolved

        async def stream(context, plan, request):
            if not case.requests:
                case.requests.append(request)
                await barrier.wait()
                raise ModelGatewayError(ModelGatewayErrorCode.MODEL_CONTEXT_LENGTH_EXCEEDED)
            async for event in upstream(context, plan, request):
                yield event

        gateway.stream_resolved = stream
        graph.service.model_gateway_factory = lambda _: gateway
        # Match open_stream: only the newly created producer inherits the binding.
        with bind_turn_material(case.material):
            producer = asyncio.create_task(graph.model(state))
        assert current_turn_material() is None
        result = await producer
        first, retry = case.requests
        assert first.messages[2:-1] == tuple(history)
        assert retry.messages[2:-1] == tuple(history[-2:])
        for request in case.requests:
            assert request.messages[-1].content == case.material.model_task
            assert all("以下为核对资料" not in (m.content or "") for m in request.messages[:-1])
            start, end = request.user_task_span
            assert request.messages[-1].content[start:end] == graph.run.input_text
        assert result["final_output"] == "".join(_deltas(graph)) == "回答"
        assert result["turn_transcript"][0] == ModelMessage("user", graph.run.input_text)
        assert result["messages"][-2] == state["messages"][-1] == result["turn_transcript"][0]
        assert "以下为核对资料" not in repr(
            (state, result, _metadata(graph), graph._emit.await_args_list)
        )

    async with asyncio.timeout(10):
        await asyncio.gather(*(run(index) for index in range(parties)))
    assert owned.await_count == 2 * parties


@pytest.mark.parametrize("window", [32_768, 64_000])
def test_full_history_evicts_old_pairs_before_grounding(releases, window):
    # Exercise both repository publication fixture sizes, not a live deployment pin.
    history = [
        message
        for i in range(DEFAULT_THREAD_CONTEXT_MAX_TURNS)
        for message in (
            ModelMessage("user", str(i) + "甲" * 5000),
            ModelMessage("assistant", "乙" * 4800),
        )
    ]
    case = _grounded(0, history, releases[-1])
    spec = case.state["spec"]
    profile = spec.model_plan.primary
    caps = replace(profile.capabilities, max_context_tokens=window)
    plan = replace(spec.model_plan, primary=replace(profile, capabilities=caps))
    case.state["spec"] = replace(spec, model_plan=plan)
    with bind_turn_material(case.material):
        admitted = case.graph._admit_context(case.state)
    usage = admitted.usage
    assert usage.reserved_output == TARGET_TOKENS
    assert usage.available_input == window - TARGET_TOKENS
    assert usage.estimated_input_before > usage.available_input >= usage.estimated_input_after
    assert admitted.messages[-1].content == case.material.model_task
    retained = admitted.messages[2:-1]
    assert 0 < len(retained) < len(history) and len(retained) % 2 == 0
    assert retained == tuple(history[-len(retained) :])
