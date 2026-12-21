"""Delegation registration through parent observation, admission and transcript."""

import json
from dataclasses import replace

import pytest

from packages.agent_runtime.evidence_registry import visible_evidence_registry
from packages.agent_runtime.research_runtime import _register_evidence
from packages.agent_runtime.research_subagents import (
    DELEGATE_RESEARCH_SUBTASKS,
    delegate_research_subtasks_definition,
)
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage, ModelToolCall
from packages.tools.contracts import ToolResult, ToolSourceKind
from tests.unit.test_runtime_rag_evidence_projection import (
    _definition,
    _frozen_spec,
    _identifiers,
    _model_graph,
    _observation_state,
    _record,
)


def _registered(graph, *, transcript=False):
    output = {"subagent_results": [{"summary": "findings"}], "evidence_refs": ["invented"]}
    state = _observation_state(
        graph, definition=delegate_research_subtasks_definition(), payload={"data": output}
    )
    state["messages"] = [
        ModelMessage("system", "policy"),
        ModelMessage("system", "answer"),
        ModelMessage("user", "question"),
        *state["messages"],
    ]
    if transcript:
        state["turn_transcript"] = state["messages"][2:]
    refs = [_identifiers(1), _identifiers(2)]
    state["effective_knowledge_snapshots"] = refs
    _register_evidence(
        state,
        graph.run.id,
        [{"results": [_record(1, "x" * 2000), _record(2, "完整证据")], "evidence_refs": refs}],
        output,
        5000,
    )
    return state, output


def _second_result(state, definition, output):
    name = definition.identity
    state["tool_definitions"][name] = definition
    state["proposed_tool_calls"].append({"name": name, "tool_call_id": "c2", "arguments": {}})
    state["executed_observations"]["c2"] = ToolResult.success(output)
    assistant = state["messages"][-1]
    state["messages"][-1] = replace(
        assistant, tool_calls=(*assistant.tool_calls, ModelToolCall(name, {}, "c2"))
    )
    if "turn_transcript" in state:
        state["turn_transcript"][-1] = state["messages"][-1]


@pytest.mark.asyncio
async def test_read_node_update_survives_checkpoint_boundary_with_offload_enabled():
    requests = []
    graph = _model_graph(request_sink=requests)
    graph.service.artifact_recorder = None
    state = _observation_state(
        graph, definition=delegate_research_subtasks_definition(), payload={"data": {}}
    )
    state.pop("executed_observations")
    state.update(
        pending_tool_calls=state["proposed_tool_calls"],
        effective_knowledge_snapshots=[_identifiers(1)],
        spec=_frozen_spec(20000),
    )
    state["messages"][:0] = [
        ModelMessage("system", "policy"),
        ModelMessage("system", "answer"),
        ModelMessage("user", "question"),
    ]
    state["runtime"].update(
        max_steps=5, max_parallel_reads=1, tool_output_offload={"enabled": True}
    )

    async def delegate(local_state, arguments):
        output = {}
        _register_evidence(
            local_state,
            graph.run.id,
            [{"results": [_record(1)], "evidence_refs": [_identifiers(1)]}],
            output,
            5000,
        )
        return ToolResult.success(output)

    graph._execute_research_subagents = delegate
    # Only node return values cross the graph boundary.
    state.update(await graph.read_execute(dict(state)))
    assert not state["staged_tool_artifacts"]
    assert state["rag_evidence_sequence"] == 1
    state.update(await graph.observation(dict(state)))
    update = await graph.model(dict(state))
    assert set(update["rag_evidence_registry"]) == {"R00001E1"}
    assert (
        visible_evidence_registry(requests[0].messages, state["rag_evidence_registry"])
        == update["rag_evidence_registry"]
    )


@pytest.mark.asyncio
async def test_two_delegations_share_retrieval_pool_newest_first():
    requests = []
    graph = _model_graph(request_sink=requests)
    state, _ = _registered(graph)
    output = {}
    _register_evidence(
        state,
        graph.run.id,
        [{"results": [_record(2, "second")], "evidence_refs": [_identifiers(2)]}],
        output,
        5000,
    )
    _second_result(state, delegate_research_subtasks_definition(), output)
    state.update(await graph.observation(state))
    assert len(state["rag_evidence_registry"]) == 3
    state["runtime"]["context_budget"]["max_retrieval_tokens"] = 100
    state["runtime"]["max_steps"] = 5
    state["spec"] = _frozen_spec(20000)
    update = await graph.model(state)
    assert set(update["rag_evidence_registry"]) == {"R00002E1"}
    first, second = [m for m in requests[0].messages if m.role == "tool"]
    assert "findings" in first.content and "research_evidence" not in first.content
    assert "R00002E1" in second.content


@pytest.mark.asyncio
async def test_direct_retrieval_remains_replayable_in_mixed_exchange():
    graph = _model_graph(request_sink=[])
    state, _ = _registered(graph, transcript=True)
    _second_result(
        state,
        replace(_definition(), retrieval_config={"evidence_projection": "compact_v1"}),
        {"results": [_record(1)], "evidence_refs": [_identifiers(1)]},
    )
    update = await graph.observation(state)
    assert len(update["rag_evidence_registry"]) == 3
    replayable = update["turn_evidence_registry"]
    assert set(replayable) == {f"T{graph.run.id.hex[:20]}R00002E1"}
    assert visible_evidence_registry(update["turn_transcript"], replayable) == replayable


@pytest.mark.asyncio
@pytest.mark.parametrize("shrink", ["observation", "tool", "retrieval", "none", "empty"])
async def test_parent_delivery_and_cleanup(shrink):
    requests = []
    graph = _model_graph(request_sink=requests)
    state, output = _registered(graph)
    if shrink == "observation":
        state["runtime"]["context_budget"]["max_tool_result_tokens"] = 180
        output["subagent_results"][0]["summary"] = "z" * 10000
    if shrink == "empty":
        state["runtime"]["context_budget"]["max_tool_result_tokens"] = 45
    state.update(await graph.observation(state))
    both = {"R00001E1", "R00001E2"}
    assert state["rag_evidence_sequence"] == 1
    expected = {"observation": {"R00001E2"}, "empty": set()}.get(shrink, both)
    assert set(state["rag_evidence_registry"]) == expected
    assert len(output["research_evidence"]["results"]) == 2
    state["runtime"]["max_steps"] = 5
    state["spec"] = _frozen_spec(20000)
    if shrink in ("tool", "retrieval"):
        key = "max_tool_result_tokens" if shrink == "tool" else "max_retrieval_tokens"
        state["runtime"]["context_budget"][key] = 180
        expected = {"R00001E2"}
    update = await graph.model(state)
    assert "failure_code" not in update
    sent = next(m for m in requests[0].messages if m.role == "tool")
    assert "preview" not in sent.content and "snapshot_id" not in sent.content
    assert set(update["rag_evidence_registry"]) == expected
    assert (
        visible_evidence_registry([sent], state["rag_evidence_registry"])
        == update["rag_evidence_registry"]
    )
    if expected:
        data = json.loads(sent.content)["data"]
        assert data["research_evidence"]["results"][-1] == {"id": "R00001E2", "snippet": "完整证据"}
        assert update["rag_evidence_registry"]["R00001E2"]["reference"] == _identifiers(2)
        if shrink == "none":
            assert data == output
    else:
        assert "research_evidence" not in sent.content


@pytest.mark.asyncio
async def test_delegation_does_not_bypass_history_reauthorization():
    graph = _model_graph(request_sink=[])
    state, _ = _registered(graph, transcript=True)
    update = await graph.observation(state)
    assert f"T{graph.run.id.hex[:20]}R00001E2" in update["rag_evidence_registry"]
    assert update["turn_evidence_registry"] == {}
    replay = update["turn_transcript"][-1]
    assert replay.tool_call_id == "call-1" and replay.name == DELEGATE_RESEARCH_SUBTASKS
    assert json.loads(replay.content) == {
        "status": "SUCCESS",
        "trust": "UNTRUSTED",
        "truncated": True,
    }
    assert visible_evidence_registry(update["turn_transcript"], {}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["changed", "missing", "foreign", "pre", "invalid"])
async def test_forgery_never_reaches_parent_even_if_bad_row_would_be_dropped(fault):
    graph = _model_graph(request_sink=[])
    state, output = _registered(graph)
    state["runtime"]["context_budget"]["max_tool_result_tokens"] = 180
    if fault == "changed":
        output["research_evidence"]["results"][0]["snippet"] += "forged"
    elif fault == "missing":
        del state["rag_evidence_registry"]["R00001E1"]
    elif fault == "foreign":
        state["tool_definitions"][DELEGATE_RESEARCH_SUBTASKS] = replace(
            delegate_research_subtasks_definition(), source_kind=ToolSourceKind.MCP
        )
    elif fault == "pre":
        state["pre_observations"] = state.pop("executed_observations")
    else:
        output["research_evidence"]["status"] = []
    update = await graph.observation(state)
    assert update["rag_evidence_registry"] == {}
    assert "research_evidence" not in update["messages"][-1].content


@pytest.mark.parametrize("fault", ["status", "trust", "duplicate", "ref", "format", "snippet"])
def test_visible_mapping_fails_closed(fault):
    graph = _model_graph(request_sink=[])
    state, data = _registered(graph)
    registry = state["rag_evidence_registry"]
    payload = {"status": "SUCCESS", "trust": "UNTRUSTED", "data": data}
    if fault == "status":
        payload["status"] = "ERROR"
    elif fault == "trust":
        payload["trust"] = "SYSTEM"
    elif fault == "ref":
        registry["R00001E2"]["reference"]["chunk_id"] = "invented"
    elif fault == "format":
        del data["research_evidence"]["evidence_format"]
    elif fault == "snippet":
        data["research_evidence"]["results"][0]["snippet"] = "invented"
    msg = ModelMessage("tool", json.dumps(payload), DELEGATE_RESEARCH_SUBTASKS, "c")
    assert visible_evidence_registry([replace(msg, name="other")], registry) == {}
    with pytest.raises(AgentHubError, match="visible evidence mapping"):
        visible_evidence_registry([msg, msg] if fault == "duplicate" else [msg], registry)


@pytest.mark.asyncio
async def test_uncertain_delegate_stops_parent_and_does_not_summarize():
    from unittest.mock import AsyncMock

    graph = _model_graph(request_sink=[])
    graph.step = AsyncMock()
    state = _observation_state(
        graph, definition=delegate_research_subtasks_definition(), payload={"data": {}}
    )
    call_id = state["proposed_tool_calls"][0]["tool_call_id"]
    state["executed_observations"][call_id] = ToolResult.failure("UNKNOWN_OUTCOME", "Unconfirmed")
    update = await graph.observation(state)
    assert update["run_status"] == "NEEDS_ATTENTION"
    assert update["failure_code"] == "UNKNOWN_OUTCOME"
    assert "summary_boundary" not in update
    assert graph.step.await_args.args[2]["error_code"] == "UNKNOWN_OUTCOME"
