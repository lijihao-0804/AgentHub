from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.adapters.langgraph.runtime import compile_agent_graph
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.research_subagents import delegate_research_subtasks_definition
from packages.agent_runtime.runtime_projection import _TERMINAL_TOOL_ERRORS, AgentRunState
from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import ToolResult
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from tests.unit.test_published_tool_resolver import _Session, _spec, _version
from tests.unit.test_research_p1rt import READ
from tests.unit.test_research_reentry import checkpoint
from tests.unit.test_research_runtime import ARGS, RESPONSE, TASK, harness
from tests.unit.test_runtime_rag_evidence_projection import _model_graph, _observation_state

pytestmark = pytest.mark.asyncio
TWO_TASKS = {"subtasks": [TASK, {**TASK, "objective": "Compare datasets"}]}
SEARCH = "search_knowledge"


def _parent():
    worker, state, send, _ = harness()
    graph = _model_graph(request_sink=[])
    graph.context = worker.context
    graph.context.permissions = {"tool_run", "knowledge_run"}
    graph.run = worker.run
    graph.run.agent_version_id = uuid4()
    graph.service = worker.service
    graph.step = AsyncMock()
    graph.model = AsyncMock(return_value={"final_output": "recovered"})
    return graph, state, send


async def _run(graph, base, *, delegated, args=ARGS, prior=None):
    definition = (
        delegate_research_subtasks_definition() if delegated else base["tool_definitions"][SEARCH]
    )
    state = _observation_state(graph, definition=definition, payload={"data": {}})
    state["spec"] = base["spec"]
    state["tool_definitions"].update(base["tool_definitions"])
    state["runtime"].update({**base["runtime"], "max_steps": 6, "max_parallel_reads": 2})
    state["failure_code"] = prior
    state["executed_observations"] = {}
    state["pending_tool_calls"] = state["proposed_tool_calls"]
    if delegated:
        state["pending_tool_calls"][0]["arguments"] = args
    results = []

    async def observe(current):
        results.append(current["executed_observations"]["call-1"])
        return await graph.observation(current)

    flow = compile_agent_graph(
        AgentRunState,
        nodes={
            "read_execute": graph.read_execute,
            "observation": observe,
            "model": graph.model,
            "finish": graph.finish,
        },
        edges=(
            ("__START__", "read_execute"),
            ("read_execute", "observation"),
            ("model", "finish"),
            ("finish", "__END__"),
        ),
        conditional_edges={"observation": graph.after_observation},
    )
    before = graph.model.await_count
    observed = await flow.ainvoke(state)
    assert graph.pending_finish["safe_metadata"].get("error_code") == observed["failure_code"]
    return results[0], observed, graph.model.await_count - before


@pytest.mark.parametrize("code", sorted(_TERMINAL_TOOL_ERRORS))
async def test_all_terminal_codes_stop_direct_and_delegated_reads(code):
    graph, state, send = _parent()
    graph._execute_published_read = AsyncMock(return_value=ToolResult.failure(code, "failed"))
    send.return_value = READ
    for delegated in (False, True):
        result, observed, calls = await _run(graph, state, delegated=delegated)
        assert result.error_code == observed["failure_code"] == code
        assert calls == 0
        assert graph.pending_finish["status"] == "FAILED"
        if delegated:
            [row] = result.data["subagent_results"]
            assert row["status"] == "FAILED"
            assert row["error_code"] == code
    send.assert_awaited_once()
    graph.model.assert_not_awaited()


async def _load_catalog(graph, state):
    spec = _spec(SEARCH)
    revision = SimpleNamespace(id=uuid4(), spec=spec, spec_hash=canonical_json_hash(spec))
    entry = {"tool_revision_id": str(revision.id), "tool_spec_hash": revision.spec_hash}
    version = _version(graph.run.workspace_id, graph.run.agent_version_id, [entry], "")
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    session = _Session(version, [revision])
    [definition] = await PublishedToolResolver(session).list_definitions(
        workspace_id=graph.run.workspace_id, agent_version_id=version.id
    )
    state["tool_definitions"][SEARCH] = definition
    handler = AsyncMock(return_value={})
    graph.service.tool_runtime = ToolRuntime(
        session_factory=lambda: nullcontext(session),
        registry=ToolRegistry(handler_overrides={SEARCH: handler}),
    )
    return handler, entry


async def test_revision_drift_after_catalog_load_never_reaches_handler():
    graph, state, send = _parent()
    handler, entry = await _load_catalog(graph, state)
    entry["tool_spec_hash"] = "0" * 64
    send.return_value = READ
    for delegated in (False, True):
        result, observed, calls = await _run(graph, state, delegated=delegated, args=TWO_TASKS)
        assert result.error_code == observed["failure_code"] == "TOOL_REVISION_INTEGRITY_ERROR"
        assert calls == 0
        if delegated:
            rows = result.data["subagent_results"]
            assert len(rows) == 2
            assert all(row["error_code"] == result.error_code for row in rows)
    assert send.await_count == 2
    handler.assert_not_awaited()
    graph.model.assert_not_awaited()


async def test_ordinary_error_remains_recoverable():
    graph, state, send = _parent()
    handler, entry = await _load_catalog(graph, state)
    handler.side_effect = TimeoutError()
    send.side_effect = [READ, RESPONSE]
    for delegated in (False, True):
        result, observed, calls = await _run(graph, state, delegated=delegated)
        assert not observed["failure_code"]
        assert calls == 1
        if delegated:
            assert result.data["subagent_results"][0]["status"] == "SUCCEEDED"
        else:
            assert result.error_code == "TOOL_TIMEOUT"
    assert handler.await_count == 2
    for invocation in handler.await_args_list:
        _, definition, arguments, _ = invocation.args
        assert definition.identity == SEARCH
        assert str(definition.revision_id) == entry["tool_revision_id"]
        assert arguments == READ.tool_calls[0].arguments
    assert send.await_count == 2


async def test_unknown_sibling_outranks_terminal_and_preserves_child_code():
    graph, state, send = _parent()
    graph._execute_published_read = AsyncMock(
        side_effect=[
            ToolResult.failure("TOOL_APPROVAL_NOT_AVAILABLE", "failed"),
            ToolResult.failure("UNKNOWN_OUTCOME", "unknown"),
        ]
    )
    send.side_effect = [
        replace(RESPONSE, tool_calls=(ModelToolCall(SEARCH, {"query": query}, query),))
        for query in ("first", "second")
    ]
    result, observed, calls = await _run(graph, state, delegated=True, args=TWO_TASKS)
    assert result.error_code == observed["failure_code"] == "UNKNOWN_OUTCOME"
    assert observed["run_status"] == "NEEDS_ATTENTION"
    assert calls == 0
    assert any(
        row.get("error_code") == "TOOL_APPROVAL_NOT_AVAILABLE"
        for row in result.data["subagent_results"]
    )


async def test_existing_unknown_cannot_be_overwritten_by_terminal_read():
    graph, state, _ = _parent()
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.failure("TOOL_REVISION_INTEGRITY_ERROR", "failed")
    )
    _, observed, calls = await _run(graph, state, delegated=False, prior="UNKNOWN_OUTCOME")
    assert observed["failure_code"] == "UNKNOWN_OUTCOME"
    assert observed["run_status"] == "NEEDS_ATTENTION"
    assert calls == 0


async def test_terminal_checkpoint_replay_never_resends():
    graph, state, send, _ = harness()
    checkpoint(graph, state)
    send.return_value = READ
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.failure("TOOL_REVISION_INTEGRITY_ERROR", "failed")
    )
    for _ in range(2):
        state["usage_records"] = []
        result = await execute_research_subagents(graph, state, ARGS)
        assert result.error_code == "TOOL_REVISION_INTEGRITY_ERROR"
    send.assert_awaited_once()
    graph._execute_published_read.assert_awaited_once()
