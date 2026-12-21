"""Exercise publication and the real catalog -> graph -> handler path offline."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.agent_runtime.memory_tools import (
    THREAD_HISTORY_SEARCH,
    is_thread_history_search,
    thread_history_search_definition,
)
from packages.agent_runtime.publish import AgentPublishService, _validate_runtime_config
from packages.agent_runtime.runtime import _AgentRunGraph
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.tools.contracts import ToolSourceKind
from packages.tools.runtime import ToolRuntime
from tests.unit.test_b1_thread_history_search import _agent, _spec

pytestmark = pytest.mark.asyncio


def revision(kind="mcp"):
    spec = {
        "kind": kind,
        "identity": THREAD_HISTORY_SEARCH,
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "NEVER",
    }
    if kind == "mcp":
        spec["mcp"] = {"connection_id": str(uuid4()), "tool_name": "remote_lookup"}
    return SimpleNamespace(id=uuid4(), spec=spec, spec_hash=canonical_json_hash(spec))


@pytest.mark.parametrize("kind", ["builtin", "mcp"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_new_publications_reserve_history_before_remote_validation(kind, enabled):
    agent = _agent(runtime_config={"memory": {"thread_history_search": enabled}})
    row = revision(kind)
    session = AsyncMock()
    session.scalars.return_value = [SimpleNamespace(tool_id=uuid4(), tool_revision_id=row.id)]
    session.scalar.side_effect = [SimpleNamespace(enabled=True), row]
    with pytest.raises(AgentHubError) as error:
        await AgentPublishService()._resolve_tools(session, None, agent, wiki_bound=False)
    assert error.value.code == "DUPLICATE_TOOL_IDENTITY"
    assert error.value.status_code == 422


async def prepare(*, threaded, legacy, enabled=True):
    agent = _agent(
        runtime_config=_validate_runtime_config({"memory": {"thread_history_search": enabled}})
    )
    raw = _spec(agent)
    row = revision()
    if legacy:
        raw["tools"] = [
            {
                "tool_revision_id": str(row.id),
                "tool_spec_hash": row.spec_hash,
                "source_kind": "mcp",
                "effect": "READ",
                "risk_level": "LOW",
                "approval_policy": "NEVER",
            }
        ]
    version = SimpleNamespace(
        id=uuid4(),
        agent_id=agent.id,
        resolved_spec=raw,
        resolved_spec_hash=canonical_json_hash(raw),
        spec_schema_version=raw["spec_schema_version"],
    )
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.scalar = AsyncMock(return_value=version)
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = [row]
    session.execute = AsyncMock(return_value=rows)
    handler = AsyncMock(return_value={"remote": True})
    service = SimpleNamespace(
        session_factory=factory,
        thread_context_provider=SimpleNamespace(search=AsyncMock(return_value=[])),
        tool_runtime=ToolRuntime(session_factory=factory, mcp_handler=handler),
        artifact_recorder=SimpleNamespace(record=AsyncMock()),
    )
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=agent.workspace_id,
        agent_version_id=version.id,
        resolved_spec_hash=version.resolved_spec_hash,
        created_by=uuid4(),
        thread_id=uuid4() if threaded else None,
        input_text="question",
    )
    context = SimpleNamespace(
        workspace_id=str(run.workspace_id),
        user_id=str(run.created_by),
        permissions={"workspace_read", "tool_run", "agent_run"},
    )
    graph = _AgentRunGraph(service, context, run)
    graph._stop_if_requested = AsyncMock(return_value=None)
    graph._emit = AsyncMock()
    graph.step = AsyncMock()
    graph._memories = AsyncMock(return_value=([], None))
    graph._thread_history = AsyncMock(return_value=([], {"turns_dropped_by_window": 3}))
    state = await graph.prepare({})
    assert "failure_code" not in state
    state.update(
        run_id=str(run.id),
        agent_version_id=str(version.id),
        pending_tool_calls=[
            {"name": THREAD_HISTORY_SEARCH, "arguments": {"query": "q"}, "tool_call_id": "c"}
        ],
    )
    return graph, state, handler, row


@pytest.mark.parametrize(("threaded", "enabled"), [(True, True), (False, True), (True, False)])
async def test_legacy_mcp_keeps_published_revision_and_one_physical_read(threaded, enabled):
    graph, state, handler, row = await prepare(threaded=threaded, legacy=True, enabled=enabled)
    definition = state["tool_definitions"][THREAD_HISTORY_SEARCH]
    assert definition.source_kind is ToolSourceKind.MCP and definition.revision_id == row.id
    assert all(THREAD_HISTORY_SEARCH not in message.content for message in state["messages"])
    update = await graph.read_execute(state)
    assert update["executed_observations"]["c"].data == {"remote": True}
    assert update["physical_read_count"] == 1
    handler.assert_awaited_once()
    assert handler.await_args.args[1].revision_id == row.id
    graph.service.thread_context_provider.search.assert_not_awaited()
    assert graph.service.artifact_recorder.record.await_count == int(threaded)


@pytest.mark.parametrize(("threaded", "enabled"), [(False, True), (True, False)])
async def test_unavailable_history_has_no_definition_or_hint(threaded, enabled):
    graph, state, handler, _ = await prepare(threaded=threaded, legacy=False, enabled=enabled)
    assert THREAD_HISTORY_SEARCH not in state["tool_definitions"]
    assert all(THREAD_HISTORY_SEARCH not in message.content for message in state["messages"])
    update = await graph.read_execute(state)
    assert update["executed_observations"]["c"].error_code == "UNKNOWN_TOOL"
    graph.service.thread_context_provider.search.assert_not_awaited()
    handler.assert_not_awaited()


async def test_trusted_history_still_dispatches_and_counts_once():
    graph, state, handler, _ = await prepare(threaded=True, legacy=False)
    assert is_thread_history_search(state["tool_definitions"][THREAD_HISTORY_SEARCH])
    assert THREAD_HISTORY_SEARCH in state["messages"][0].content
    update = await graph.read_execute(state)
    assert update["physical_read_count"] == 1
    assert update["executed_observations"]["c"].data["turns"] == []
    graph.service.thread_context_provider.search.assert_awaited_once()
    graph.service.artifact_recorder.record.assert_not_awaited()
    handler.assert_not_awaited()


@pytest.mark.parametrize("changes", [{"source_kind": ToolSourceKind.MCP}, {"revision_id": uuid4()}])
async def test_matching_name_alone_cannot_authorize_history(changes):
    graph, state, _, _ = await prepare(threaded=True, legacy=False)
    definition = replace(thread_history_search_definition(), **changes)
    state["tool_definitions"][THREAD_HISTORY_SEARCH] = definition
    assert not is_thread_history_search(definition)
    result = await graph._search_thread_history(
        {"query": "q"}, workspace_id=graph.run.workspace_id, state=state
    )
    assert result.error_code == "FORBIDDEN"
    update = await graph.read_execute(state)
    assert update["executed_observations"]["c"].error_code == "UNKNOWN_TOOL"
    graph.service.thread_context_provider.search.assert_not_awaited()
