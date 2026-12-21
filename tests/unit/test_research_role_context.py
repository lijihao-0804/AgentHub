"""Published role discovery, model context and dispatch policy without provider I/O."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.deferred_tools import SEARCH_TOOLS
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.research_subagents import DELEGATE_RESEARCH_SUBTASKS
from packages.agent_runtime.runtime_domains import ResearchPolicy
from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.contracts import ModelMessage, ModelToolCall
from packages.tools.contracts import ToolRisk, ToolSourceKind
from packages.tools.runtime import PublishedToolCatalog
from tests.unit.test_agent_publish import _agent, _spec
from tests.unit.test_ce01_artifact_runtime import _execute, _runtime
from tests.unit.test_deferred_tools import catalog
from tests.unit.test_research_multi_agent import _tool_def
from tests.unit.test_research_p1rt import follow
from tests.unit.test_research_runtime import ARGS, TASK, harness

pytestmark = pytest.mark.asyncio


async def prepare(tmp_path, monkeypatch, runtime, definitions):
    graph, state = _runtime(tmp_path)
    agent = _agent(runtime_config=runtime)
    raw = _spec(agent)
    version = SimpleNamespace(
        id=graph.run.agent_version_id,
        agent_id=uuid4(),
        resolved_spec=raw,
        resolved_spec_hash=canonical_json_hash(raw),
        spec_schema_version=raw["spec_schema_version"],
    )
    graph.context.workspace_id = str(agent.workspace_id)
    graph.run.resolved_spec_hash = version.resolved_spec_hash
    graph.run.thread_id = None
    session = SimpleNamespace(scalar=AsyncMock(return_value=version))
    graph.service.session_factory = lambda: nullcontext(session)
    monkeypatch.setattr(PublishedToolCatalog, "list", AsyncMock(return_value=definitions))
    graph._memories = AsyncMock(return_value=([], None))
    graph._thread_history = AsyncMock(return_value=([], None))
    state.update(await graph.prepare({}))
    assert "failure_code" not in state
    return graph, state


def admitted_roles(graph, state):
    tools = {tool.name: tool for tool in graph._admit_context(state).tool_definitions}
    delegate = tools.get(DELEGATE_RESEARCH_SUBTASKS)
    if delegate is None:
        return []
    items = delegate.parameters["properties"]["subtasks"]["items"]
    return items["properties"]["role"]["enum"]


@pytest.mark.parametrize("enabled", [None, False, True])
async def test_frozen_default_role_context(tmp_path, monkeypatch, enabled):
    runtime = {} if enabled is None else {"research_subagents": {"enabled": enabled}}
    definitions = [
        _tool_def("search_knowledge"),
        replace(_tool_def("remote.get_paper"), risk_level=ToolRisk.HIGH),
    ]
    graph, state = await prepare(tmp_path, monkeypatch, runtime, definitions)
    assert admitted_roles(graph, state) == (["paper_reader"] if enabled else [])
    if not enabled:
        assert "research_subagents" not in state["spec"].runtime


async def test_deferred_role_context_rotates_with_visible_reads(tmp_path, monkeypatch):
    remote = replace(_tool_def("remote.search_papers"), source_kind=ToolSourceKind.MCP)
    graph, state = await prepare(
        tmp_path,
        monkeypatch,
        {"research_subagents": {"enabled": True}, "deferred_tool_threshold": 20},
        [remote, *catalog().values()],
    )
    assert admitted_roles(graph, state) == []
    for query, expected in [(remote.identity, ["paper_discovery"]), ("remote_17", [])]:
        state["messages"].append(
            ModelMessage(
                "assistant", tool_calls=(ModelToolCall(SEARCH_TOOLS, {"query": query}, "cycle"),)
            )
        )
        await _execute(graph, state, SEARCH_TOOLS, query=query)
        assert admitted_roles(graph, state) == expected


async def test_opted_in_defaults_reject_single_goal_and_allow_followup():
    graph, state, send, _ = harness()
    state["runtime"]["research_subagents"]["enabled"] = True
    state["tool_definitions"]["remote.get_paper"] = _tool_def("remote.get_paper")
    duplicate = dict(TASK, objective="  FIND  RESULTS ", role="paper_discovery")
    for args in (ARGS, {"subtasks": [TASK, duplicate]}):
        result = await execute_research_subagents(graph, state, args)
        assert result.error_code == "SINGLE_GOAL_DELEGATION"
    send.assert_not_awaited()
    args = {"subtasks": [TASK, dict(duplicate, objective="Check related papers")]}
    result = await execute_research_subagents(graph, state, args)
    assert result.data["orchestration_metrics"]["succeeded_count"] == 2
    sid = result.data["subagent_results"][0]["subagent_id"]
    result = await execute_research_subagents(graph, state, follow(sid, "Check table 2"))
    assert result.data["subagent_results"][0]["reused"]
    assert send.await_count == 3


async def test_legacy_unconfigured_dispatch_keeps_single_task_compatibility():
    graph, state, send, _ = harness()
    state["runtime"].pop("research_subagents")
    state["runtime"]["query_rewrite"] = "paper_comparison_v2"
    ResearchPolicy.register(state["spec"], state["tool_definitions"])
    definition = state["tool_definitions"][DELEGATE_RESEARCH_SUBTASKS]
    assert "Delegate 1 to 3" in definition.description
    result = await execute_research_subagents(graph, state, ARGS)
    assert result.data["orchestration_metrics"]["succeeded_count"] == 1
    send.assert_awaited_once()


async def test_explicit_template_context_keeps_its_deferred_binding(tmp_path, monkeypatch):
    remote = replace(_tool_def("remote.search_papers"), source_kind=ToolSourceKind.MCP)
    template = {
        "template_id": "literature",
        "allowed_tools": [remote.identity],
        "system_prompt": "Search literature.",
    }
    graph, state = await prepare(
        tmp_path,
        monkeypatch,
        {
            "subagents": {"enabled": True, "templates": [template]},
            "deferred_tool_threshold": 20,
        },
        [remote, *catalog().values()],
    )
    assert remote.identity not in state["tool_definitions"]
    assert admitted_roles(graph, state) == ["literature"]


async def test_legacy_rewrite_does_not_enable_support_delegation():
    spec = SimpleNamespace(
        runtime={
            "query_rewrite": "paper_comparison_v2",
            "support_answer_policy": "support_facts_v1",
        }
    )
    tools = {"search_knowledge": _tool_def("search_knowledge")}
    ResearchPolicy.register(spec, tools)
    assert DELEGATE_RESEARCH_SUBTASKS not in tools
