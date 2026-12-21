"""Selector inheritance, nested dispatch and the shared physical read allowance."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.core.canonical.json_hash import canonical_json_hash
from packages.knowledge.contracts import EVIDENCE_SELECTORS
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import ToolResult, ToolSourceKind
from packages.tools.runtime import PublishedToolResolver
from tests.unit.test_published_tool_resolver import _Session, _spec
from tests.unit.test_research_runtime import RESPONSE, TASK, harness
from tests.unit.test_runtime_rag_evidence_projection import _model_graph

pytestmark = pytest.mark.asyncio


async def _published(graph, name, source, selector):
    spec = _spec(name)
    spec["input_schema"] = {"type": "object", "properties": {"query": {"type": "string"}}}
    if source is ToolSourceKind.MCP:
        spec.update(kind="mcp", mcp={"connection_id": str(uuid4()), "tool_name": "get_paper"})
    revision = SimpleNamespace(id=uuid4(), spec=spec, spec_hash=canonical_json_hash(spec))
    retrieval = {"evidence_set_selector": selector, "final_top_k": 5}
    if selector == "per_hop_rerank":
        retrieval["per_hop_complementary"] = True
    frozen = {
        "tools": [{"tool_revision_id": str(revision.id), "tool_spec_hash": revision.spec_hash}],
        "retrieval": retrieval,
    }
    version = SimpleNamespace(resolved_spec=frozen, resolved_spec_hash=canonical_json_hash(frozen))
    resolver = PublishedToolResolver(_Session(version, [revision]))
    scope = dict(workspace_id=graph.run.workspace_id, agent_version_id=graph.run.agent_version_id)
    (listed,) = await resolver.list_definitions(**scope)
    snapshot = {"snapshot_id": str(uuid4()), "snapshot_hash": "frozen"}
    rebound = await resolver.resolve(
        **scope, tool_identity=name, effective_snapshot_refs=(snapshot,)
    )
    assert rebound.snapshot_refs == (snapshot,)
    for definition in (listed, rebound):
        assert definition.source_kind is source
        assert definition.retrieval_config["final_top_k"] == 5
        if source is ToolSourceKind.BUILTIN and name == "search_knowledge":
            assert definition.retrieval_config["evidence_set_selector"] == selector
            if selector == "per_hop_rerank":
                assert definition.retrieval_config["per_hop_complementary"] is True
        else:
            assert "evidence_set_selector" not in definition.retrieval_config
            assert "per_hop_complementary" not in definition.retrieval_config
    assert canonical_json_hash(frozen) == version.resolved_spec_hash
    return listed


async def _delegate(name, source, selector, *, legacy=False):
    child, state, send, _ = harness()
    graph = _model_graph(request_sink=[])
    graph.run, graph.context, graph.service = child.run, child.context, child.service
    graph.run.agent_version_id = uuid4()
    execute = AsyncMock(return_value=ToolResult.success({"title": "synthetic"}))
    graph.service.tool_runtime = SimpleNamespace(execute=execute)
    definition = await _published(graph, name, source, selector)
    if legacy:
        definition = replace(definition, retrieval_config={"evidence_set_selector": selector})
    state["tool_definitions"] = {name: definition}
    state["runtime"].update(max_tool_calls=1, max_parallel_reads=1)
    observations = []

    async def propose(profile, credential, request):
        last = request.messages[-1]
        if last.role == "tool":
            observations.append(json.loads(last.content))
            return RESPONSE
        query = str(send.await_count)
        return replace(RESPONSE, tool_calls=(ModelToolCall(name, {"query": query}, query),))

    send.side_effect = propose
    args = {"subtasks": [TASK, dict(TASK, objective="Read the second paper")]}
    result = await execute_research_subagents(graph, state, args)
    assert not result.error_code
    assert len(observations) == 2
    return execute, state.get("physical_read_count", 0), observations


@pytest.mark.parametrize(
    ("name", "source", "legacy"),
    [
        ("get_paper", ToolSourceKind.MCP, False),
        ("get_paper", ToolSourceKind.MCP, True),
        ("search_knowledge", ToolSourceKind.MCP, True),
        ("get_paper", ToolSourceKind.BUILTIN, True),
    ],
)
async def test_unrelated_reads_share_one_slot_under_complementary(name, source, legacy):
    execute, count, observations = await _delegate(name, source, "complementary_v1", legacy=legacy)
    execute.assert_awaited_once()
    assert execute.await_args.kwargs["tool_identity"] == name
    assert "selector_binding" not in execute.await_args.kwargs
    assert count == 1
    assert [row["title"] for row in observations if "title" in row] == ["synthetic"]
    assert [row["error"] for row in observations if "error" in row] == [
        "AGENT_MAX_TOOL_CALLS_EXCEEDED"
    ]


@pytest.mark.parametrize("selector", EVIDENCE_SELECTORS)
async def test_builtin_nested_selector_is_blocked_before_read_reservation(selector):
    execute, count, observations = await _delegate(
        "search_knowledge", ToolSourceKind.BUILTIN, selector
    )
    execute.assert_not_awaited()
    assert count == 0
    assert [row["error"] for row in observations] == ["RESEARCH_SELECTOR_DISABLED"] * 2


async def test_per_hop_options_stay_off_mcp_after_snapshot_rebinding():
    graph = _model_graph(request_sink=[])
    graph.run.workspace_id = uuid4()
    await _published(graph, "get_paper", ToolSourceKind.MCP, "per_hop_rerank")
