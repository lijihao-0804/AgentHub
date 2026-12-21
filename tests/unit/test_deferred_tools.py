from dataclasses import replace

import pytest
from pydantic import ValidationError

from apps.api.schemas.agents import RuntimeConfigRequest
from packages.agent_runtime.deferred_tools import SEARCH_TOOLS, partition_catalog, search_catalog
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.kv_prefix import static_prefix_hash
from packages.agent_runtime.publish import _validate_runtime_config
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage, ModelToolCall
from packages.tools.contracts import ToolApprovalPolicy, ToolEffect, ToolSourceKind
from tests.unit.test_agent_publish import _agent, _spec
from tests.unit.test_ce01_artifact_runtime import _execute, _runtime
from tests.unit.test_runtime_rag_evidence_projection import _definition


def catalog():
    return {
        f"remote_{i}": replace(
            _definition(identity=f"remote_{i}", source_kind=ToolSourceKind.MCP),
            effect=ToolEffect.WRITE,
            approval_policy=ToolApprovalPolicy.ALWAYS,
            description=f"service {i} with isolated metadata",
        )
        for i in range(25)
    }


def test_frozen_threshold_and_legacy_catalog():
    agent = _agent()
    definitions = catalog()
    assert partition_catalog(definitions, {}) == (definitions, {})
    assert partition_catalog(definitions, {"deferred_tool_threshold": 25}) == (definitions, {})
    request = RuntimeConfigRequest(deferred_tool_threshold=20)
    agent.runtime_config = _validate_runtime_config(request.model_dump(exclude_none=True))
    parsed = parse_frozen_agent_spec(_spec(agent), workspace_id=agent.workspace_id)
    assert parsed.runtime["deferred_tool_threshold"] == 20
    with pytest.raises(ValidationError):
        RuntimeConfigRequest(deferred_tool_threshold=True)
    with pytest.raises(AgentHubError):
        partition_catalog({**definitions, SEARCH_TOOLS: _definition()}, parsed.runtime)


@pytest.mark.asyncio
async def test_hidden_calls_cannot_dispatch_and_catalog_rotates_after_observation(tmp_path):
    graph, state = _runtime(tmp_path)
    definitions = catalog()
    runtime = {"deferred_tool_threshold": 20}
    visible, deferred = partition_catalog({**definitions, **state["tool_definitions"]}, runtime)
    state.update(tool_definitions=visible, deferred_tools=deferred)
    state["runtime"].update(runtime)
    assert SEARCH_TOOLS in visible and not set(definitions).intersection(visible)
    state["pending_tool_calls"] = [
        {"name": "remote_17", "tool_call_id": "blind", "arguments": {}, "invalid_code": None}
    ]
    denied = await graph.policy(state)
    assert denied["pre_observations"]["blind"].error_code == "UNKNOWN_TOOL"
    state["messages"].append(
        ModelMessage(
            "assistant", tool_calls=(ModelToolCall(SEARCH_TOOLS, {"query": "remote_17"}, "cycle"),)
        )
    )
    _, result = await _execute(graph, state, SEARCH_TOOLS, query="remote_17")
    assert result["data"]["tools"] == [{"name": "remote_17", "effect": "WRITE"}]
    selected = state["tool_definitions"]["remote_17"]
    assert selected is definitions["remote_17"]
    assert selected.approval_policy == ToolApprovalPolicy.ALWAYS
    assert "remote_17" in [tool.name for tool in graph._admit_context(state).tool_definitions]
    first, change = search_catalog(state, {"query": "*"})
    assert first.data["next_offset"] == 3
    assert len(set(change["tool_definitions"]).intersection(definitions)) == 3
    assert "remote_17" not in change["tool_definitions"]
    assert search_catalog(state, {"query": "*", "offset": True})[1] == {}


def test_prefix_depends_only_on_visible_catalog_and_static_messages(tmp_path):
    graph, _ = _runtime(tmp_path)
    definitions = catalog()

    def prefix(all_tools):
        visible, _ = partition_catalog(all_tools, {"deferred_tool_threshold": 20})
        return static_prefix_hash(
            graph._model_tool_definitions(visible), [ModelMessage("system", "policy")]
        )

    before = prefix(definitions)
    definitions["remote_2"] = replace(definitions["remote_2"], description="changed")
    assert prefix(dict(reversed(list(definitions.items())))) == before
    assert prefix({**definitions, "search_knowledge": _definition()}) != before
