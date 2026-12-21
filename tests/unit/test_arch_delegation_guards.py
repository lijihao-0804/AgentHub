"""E02: exercise a published MCP alias through parent and child dispatch."""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.agent_runtime.models import ToolRevision
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.runtime_domains import ResearchPolicy
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.policy import EvaluationRunBinding
from packages.evaluation.tool_adapter import ToolPolicy
from packages.model_gateway.contracts import ModelToolCall
from packages.tools.contracts import ToolResult, ToolSourceKind
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from tests.unit.test_m2_run_read_budget import DELEGATE, batch, setup
from tests.unit.test_m5_research_terminal_errors import TWO_TASKS, _parent, _run
from tests.unit.test_published_tool_resolver import _Session, _version
from tests.unit.test_research_p1rt import READ
from tests.unit.test_research_reentry import checkpoint
from tests.unit.test_research_runtime import ARGS, RESPONSE, harness
from tests.unit.test_t4_thread_history_binding import revision

ALIAS = "search_knowledge"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin,parent_first", [("API", True), ("EVALUATION", True), ("EVALUATION", False)]
)
async def test_mcp_alias_shares_parent_slots_without_bypassing_evaluation_policy(
    origin, parent_first
):
    graph, state, _, _ = setup(2, 1)
    graph.context.execution_origin = origin
    graph.context.permissions = {"tool_run"}
    row = revision("mcp")
    row.spec["identity"] = ALIAS
    row.spec_hash = canonical_json_hash(row.spec)
    version = _version(
        graph.run.workspace_id,
        graph.run.agent_version_id,
        [{"tool_revision_id": str(row.id), "tool_spec_hash": row.spec_hash}],
        "",
    )
    version.resolved_spec["retrieval"]["evidence_set_selector"] = "complementary_v1"
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    checks = []

    class Catalog(_Session):
        async def scalar(self, statement):
            if statement.column_descriptions[0]["entity"] is EvaluationRunBinding:
                checks.append(statement.compile().params)
                return None
            return await super().scalar(statement)

        async def execute(self, statement):
            if statement.column_descriptions[0]["entity"] is ToolRevision:
                return await super().execute(statement)
            # No historical experiment link can authorize a binding-free evaluation.
            return Mock(all=lambda: [])

    catalog = Catalog(version, [row])
    (definition,) = await PublishedToolResolver(catalog).list_definitions(
        workspace_id=version.workspace_id, agent_version_id=version.id
    )
    state["tool_definitions"] = {ALIAS: definition}
    ResearchPolicy.register(state["spec"], state["tool_definitions"])
    builtin = AsyncMock(return_value={})
    remote = AsyncMock(return_value={"title": "remote"})
    audit = AsyncMock()
    graph.service.tool_runtime = ToolRuntime(
        session_factory=lambda: nullcontext(catalog),
        registry=ToolRegistry(handler_overrides={ALIAS: builtin}),
        tool_policy=ToolPolicy(),
        audit_sink=audit,
        mcp_handler=remote,
    )
    observations = []
    send = graph.service.model_gateway_factory(None).adapter.complete

    async def respond(profile, credential, request):
        last = request.messages[-1]
        if last.role == "tool":
            observations.append(json.loads(last.content))
            return RESPONSE
        query = str(uuid4())
        return replace(RESPONSE, tool_calls=(ModelToolCall(ALIAS, {"query": query}, query),))

    send.side_effect = respond
    parent = ModelToolCall(ALIAS, {"query": "parent"}, "parent")
    calls = (parent, DELEGATE) if parent_first else (DELEGATE,)
    result = await batch(graph, state, *calls)
    receipts = [call.kwargs["metadata"] for call in audit.record.await_args_list]
    assert len(receipts) == (2 if origin == "API" else 1)
    assert all(r["source_kind"] == "MCP" and r["tool_revision_id"] == str(row.id) for r in receipts)
    builtin.assert_not_awaited()
    if origin == "API":
        direct = result["executed_observations"]["parent"]
        assert result["physical_read_count"] == 2
        assert len(observations) == 2
        assert sum(o.get("error") == "AGENT_MAX_TOOL_CALLS_EXCEEDED" for o in observations) == 1
        assert not checks and direct.data["title"] == "remote"
        assert any(o.get("title") == "remote" for o in observations)
        assert remote.await_count == 2
        for call in remote.await_args_list:
            context, tool = call.args[:2]
            assert tool.source_kind is ToolSourceKind.MCP and tool.revision_id == row.id
            assert context.selector_binding is None
    else:
        remote.assert_not_awaited()
        assert len(checks) == 1
        assert all(
            {graph.run.id, version.workspace_id} <= set(params.values()) for params in checks
        )
        assert receipts[0]["error_code"] == "EVALUATION_BINDING_MISSING"
        assert (
            result["executed_observations"]["coordinator"].error_code == receipts[0]["error_code"]
        )
        if parent_first:
            send.assert_not_awaited()
        assert not observations


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["EVALUATION_BINDING_MISSING", "EVALUATION_BINDING_CORRUPT"])
async def test_binding_failure_ends_parent_and_child_before_another_send(code):
    graph, state, send = _parent()
    graph.context.execution_origin = "EVALUATION"
    graph._execute_published_read = AsyncMock(return_value=ToolResult.failure(code, "invalid"))
    send.side_effect = [READ, RESPONSE]
    result, observed, calls = await _run(graph, state, delegated=True)
    assert (send.await_count, calls) == (1, 0)
    assert result.error_code == observed["failure_code"] == code
    assert graph.pending_finish["status"] == "FAILED"
    (record,) = observed["usage_records"]
    assert record["cost"]["amount"] == RESPONSE.cost_estimate.amount


@pytest.mark.asyncio
async def test_binding_failure_replays_paid_step_without_dispatch():
    graph, state, send, _ = harness()
    checkpoint(graph, state)
    code = "EVALUATION_BINDING_CORRUPT"
    graph._execute_published_read = AsyncMock(return_value=ToolResult.failure(code, "invalid"))
    send.side_effect = [READ, RESPONSE]
    for _ in range(2):
        # Drop both in-memory fences and accounting, as on a fresh worker.
        graph._read_budget = None
        state.update(usage_records=[], physical_read_count=0)
        assert (await execute_research_subagents(graph, state, ARGS)).error_code == code
        assert state["physical_read_count"] == 1
        (record,) = state["usage_records"]
        assert record["cost"]["amount"] == RESPONSE.cost_estimate.amount
    send.assert_awaited_once()
    graph._execute_published_read.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("slots", [1, 2])
async def test_binding_failure_stops_queued_read_but_keeps_inflight_unknown(slots):
    graph, state, send, _ = harness()
    state["runtime"].update(max_parallel_reads=slots, max_tool_calls=4)
    code = "EVALUATION_BINDING_MISSING"
    ready = asyncio.Event()
    calls = []

    async def read(state, call):
        calls.append(call["arguments"]["query"])
        if len(calls) == 1:
            if slots == 1:
                await asyncio.sleep(0)
            else:
                await ready.wait()
            return ToolResult.failure(code, "invalid")
        ready.set()
        return ToolResult.failure("UNKNOWN_OUTCOME", "lost")

    graph._execute_published_read = read
    send.side_effect = [
        replace(RESPONSE, tool_calls=(ModelToolCall(ALIAS, {"query": q}, q),))
        for q in ("one", "two")
    ]
    result = await asyncio.wait_for(execute_research_subagents(graph, state, TWO_TASKS), 3)
    assert len(calls) == slots
    assert state["physical_read_count"] == slots
    assert result.error_code == (code if slots == 1 else "UNKNOWN_OUTCOME")
    assert send.await_count == len(state["usage_records"]) == 2
    assert all(r["cost"]["amount"] == RESPONSE.cost_estimate.amount for r in state["usage_records"])
