"""Run scratchpads are checkpointed, bounded and absent from long-term memory."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from apps.api.schemas.agents import RuntimeConfigRequest
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.publish import _validate_runtime_config
from packages.agent_runtime.runtime_graph import _retain_admission
from packages.agent_runtime.runtime_projection import AgentRunState
from packages.agent_runtime.working_state import (
    PLAN_TASK,
    initial_notes,
    propose,
    transcript_assistant,
    working_state_definition,
)
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage, ModelToolCall
from tests.unit.test_agent_publish import _agent, _spec
from tests.unit.test_ce02_context_overflow import _fixture


def test_canonical_opt_in():
    cfg = {"working_state_enabled": True}
    assert RuntimeConfigRequest.model_validate(cfg).working_state_enabled
    agent = _agent(runtime_config=cfg)
    assert parse_frozen_agent_spec(_spec(agent), workspace_id=agent.workspace_id).runtime[
        "working_state_enabled"
    ]
    assert _validate_runtime_config({}) == _validate_runtime_config(
        {"working_state_enabled": False}
    )
    for value in (1, None, "true", {}):
        with pytest.raises(AgentHubError):
            _validate_runtime_config({"working_state_enabled": value})
        with pytest.raises(ValidationError):
            RuntimeConfigRequest.model_validate({"working_state_enabled": value})


def test_reject_unbounded_or_forged_state_and_preserve_authoritative_goal():
    notes = initial_notes("goal")
    for arguments in (
        {"revision": False, "completed": ["done"]},
        {"revision": 0, "goal": "change"},
        {"revision": 0, "constraints": ["x" * 241]},
        {"revision": 0, "completed": ["x"] * 9},
        {"revision": 0, "completed": ["中" * 240] * 8},
    ):
        result, update = propose(notes, arguments)
        assert result.error_code and not update
    assert notes == initial_notes("goal")


@pytest.mark.asyncio
async def test_plan_is_atomic_at_read_checkpoint_and_does_not_enter_artifact_or_thread_history():
    fixture = _fixture()
    graph, state = fixture.graph, fixture.state
    graph.service = SimpleNamespace(artifact_recorder=None)
    state["runtime"].update(working_state_enabled=True, max_parallel_reads=3)
    state["working_state"] = initial_notes("original")
    state["tool_definitions"] = {PLAN_TASK: working_state_definition()}
    arguments = {"revision": 0, "decisions": ["private-notes"], "next_steps": ["verify"]}
    call = {"name": PLAN_TASK, "arguments": arguments, "tool_call_id": "p"}
    state.update(proposed_tool_calls=[call], pending_tool_calls=[call])
    builder = StateGraph(AgentRunState)
    builder.add_node("read", graph.read_execute)
    builder.add_edge(START, "read")
    builder.add_edge("read", END)
    saver = InMemorySaver()
    config = {"configurable": {"thread_id": str(uuid4())}}
    checkpoint = {
        key: state[key]
        for key in (
            "working_state",
            "proposed_tool_calls",
            "pending_tool_calls",
            "runtime",
            "tool_definitions",
        )
    }
    await builder.compile(checkpointer=saver).ainvoke(checkpoint, config, durability="sync")
    restored = (await builder.compile(checkpointer=saver).aget_state(config)).values
    assert restored["working_state"]["revision"] == 1
    assert restored["working_state"]["decisions"] == ["private-notes"]
    assert not restored.get("memory_ids") and not restored.get("offloaded_tool_outputs")
    state.update(restored)
    state.update(await graph.observation(state))
    assert "private-notes" not in state["messages"][-1].content
    assistant = ModelMessage(
        role="assistant", tool_calls=(ModelToolCall(PLAN_TASK, arguments, "p"),)
    )
    assert "private-notes" not in str(transcript_assistant(state, assistant))
    state["pending_tool_calls"] = [call]
    stale = await graph.read_execute(state)
    assert stale["executed_observations"]["p"].error_code == "PLAN_REVISION_CONFLICT"
    assert "working_state" not in stale
    state["pending_tool_calls"] = [call, {**call, "tool_call_id": "p2"}]
    assert "working_state" not in await graph.read_execute(state)
    assert state["working_state"]["revision"] == 1


def test_notes_budget_and_tail_are_recomputed_without_checkpoint_duplication():
    fixture = _fixture()
    graph, state = fixture.graph, fixture.state
    before = graph._admit_context(state)
    state["working_state"] = initial_notes("goal")
    admission = graph._admit_context(state)
    assert admission.usage.estimated_input_after > before.usage.estimated_input_after
    assert json.loads(admission.messages[-1].content.split("\n")[-1])["goal"] == "goal"
    _retain_admission(state, admission)
    assert tuple(state["messages"]) == before.messages
    retry = graph._emergency_admission(state, admission)
    assert retry and retry.messages[-1] == admission.messages[-1]
    assert len([msg for msg in retry.messages if msg == admission.messages[-1]]) == 1


def test_high_water_handoff_is_projected_from_verified_run_data():
    from dataclasses import replace

    fixture = _fixture()
    graph, state = fixture.graph, fixture.state
    notes = initial_notes("goal")
    notes["decisions"] = ["chosen-method"]
    notes["constraints"] = ["no-write"]
    notes["next_steps"] = ["verify"]
    state["working_state"] = notes
    state["offloaded_tool_outputs"] = {"stored": {"size": 10}}
    state["messages"] = state["messages"][:3]
    for i in range(9):
        call = ModelToolCall("rows", {}, str(i))
        data = {"status": "SUCCESS", "data": "x" * 1200, "artifact_ref": "stored" if i else "fake"}
        if i == 1:
            data.update(status="ERROR", error_code="NOT_FOUND")
        state["messages"].extend(
            [
                ModelMessage(role="assistant", tool_calls=(call,)),
                ModelMessage(
                    role="tool", name="rows", tool_call_id=str(i), content=json.dumps(data)
                ),
            ]
        )
    plan = state["spec"].model_plan
    state["spec"].model_plan = replace(
        plan,
        primary=replace(
            plan.primary, capabilities=replace(plan.primary.capabilities, max_context_tokens=3000)
        ),
    )
    admission, handoff = graph._admit_with_handoff(state, 10)
    assert handoff["handoff_round"] == 10
    assert "fake" not in str(handoff)
    assert "stored" in str(handoff) and "NOT_FOUND" in str(handoff)
    assert handoff["constraints"] == ["no-write"] and handoff["decisions"] == ["chosen-method"]
    assert "verify" in admission.messages[-1].content
    assert admission.usage.estimated_input_after <= admission.usage.available_input * 0.55
    assert state["working_state"] == notes
    assert "handoff_round" not in notes
    assert [m.tool_call_id for m in admission.messages if m.role == "tool"][-1] == "8"
