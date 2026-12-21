"""Offline graph, frozen gateway and JSON checkpoint regression tests."""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.research_runtime import execute_research_subagents as run
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.tools.contracts import ToolResult
from tests.unit.test_research_p1rt import READ, child, follow
from tests.unit.test_research_report_safety import report
from tests.unit.test_research_runtime import ARGS, RESPONSE, TASK, harness

pytestmark = pytest.mark.asyncio


def checkpoint(graph, state):
    graph._checkpoint_active = True
    graph.run.resolved_spec_hash = "fixture"
    graph.execution_owner_token = None
    state["model_round_count"] = 1
    state["runtime"].pop("max_cost_micro_usd")
    store = {}

    async def execute(statement):
        if statement.is_update:
            store.update(json.loads(json.dumps(statement.compile().params["subtask_checkpoints"])))
            return SimpleNamespace(rowcount=1)
        return SimpleNamespace(scalar_one=lambda: json.loads(json.dumps(store)))

    db = SimpleNamespace(execute=execute, begin=nullcontext, get=AsyncMock(return_value=None))
    graph.service.session_factory = lambda: nullcontext(db)
    return store


async def test_replayed_reservation_requires_reconciliation():
    graph, state, send, budget = harness()
    budget.reserve_attempt.side_effect = ModelAttemptBudgetError(
        "RUN_BUDGET_ATTEMPT_REPLAYED", "already reserved"
    )
    result = await run(graph, state, ARGS)
    send.assert_not_awaited()
    assert result.error_code == "UNKNOWN_OUTCOME"
    assert child(result)["cost_micro_usd"] is None


async def test_ambiguous_gateway_reply_cannot_be_masked():
    graph, state, send, _ = harness()
    send.side_effect = [
        ModelGatewayError(ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE, retryable=True),
        RESPONSE,
    ]
    assert (await run(graph, state, ARGS)).error_code == "UNKNOWN_OUTCOME"
    assert not state["research_sessions"]


async def test_unknown_checkpoint_blocks_redispatch_and_restores_paid_step():
    graph, state, send, _ = harness()
    checkpoint(graph, state)
    send.return_value = READ
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.failure("UNKNOWN_OUTCOME", "lost response")
    )
    for _ in range(2):
        state["usage_records"] = []
        assert (await run(graph, state, ARGS)).error_code == "UNKNOWN_OUTCOME"
        assert len(state["usage_records"]) == 1
    send.assert_awaited_once()
    graph._execute_published_read.assert_awaited_once()


async def test_completed_followup_survives_expired_session_without_renewing_it():
    graph, state, send, _ = harness()
    sid = child(await run(graph, state, ARGS))["subagent_id"]
    store = checkpoint(graph, state)
    args = follow(sid, "Check table three")
    assert child(await run(graph, state, args))["status"] == "SUCCEEDED"
    state["research_sessions"].clear()
    next(iter(store["results"].values()))["session"]["expires"] = 0
    result = await run(graph, state, args)
    assert result.error_code is None
    assert child(result)["status"] == "SUCCEEDED"
    assert not state["research_sessions"]
    assert send.await_count == 2


async def test_default_roles_do_not_discover_deferred_reads():
    graph, state, send, _ = harness()
    state["deferred_tools"] = state["tool_definitions"]
    state["tool_definitions"] = {}
    assert (await run(graph, state, ARGS)).error_code == "INVALID_SUBAGENT_ROLE"
    send.assert_not_awaited()


def retrieval(snapshot):
    ref = dict(
        knowledge_base_id="kb", snapshot_id=snapshot, document_revision_id="r", chunk_id="c1"
    )
    return ToolResult.success(
        {"results": [{**ref, "snippet": "accuracy 91.2%"}], "evidence_refs": [ref]}
    )


async def test_foreign_snapshot_cannot_validate_worker_report():
    graph, state, send, _ = harness()
    state["effective_knowledge_snapshots"] = [dict(knowledge_base_id="kb", snapshot_id="bound")]
    graph._execute_published_read = AsyncMock(return_value=retrieval("foreign"))
    send.side_effect = [READ, replace(RESPONSE, content=report())]
    result = await run(graph, state, ARGS)
    assert child(result)["report_status"] == "INVALID"
    assert not state["research_sessions"]


async def test_shared_read_checkpoint_carries_each_consumers_evidence():
    graph, state, send, _ = harness()
    store = checkpoint(graph, state)
    state["effective_knowledge_snapshots"] = [dict(knowledge_base_id="kb", snapshot_id="bound")]
    graph._execute_published_read = AsyncMock(return_value=retrieval("bound"))

    async def respond(profile, credential, request):
        await asyncio.sleep(0)
        return RESPONSE if request.messages[-1].role == "tool" else READ

    send.side_effect = respond
    args = {"subtasks": [TASK, {**TASK, "objective": "Review ablations"}]}
    result = await run(graph, state, args)
    assert result.data["orchestration_metrics"]["succeeded_count"] == 2
    graph._execute_published_read.assert_awaited_once()
    assert len(store["results"]) == 2
    assert all(entry["evidence"] for entry in store["results"].values())


async def test_invalid_paid_report_is_terminal_on_checkpoint_reentry():
    graph, state, send, _ = harness()
    store = checkpoint(graph, state)
    send.return_value = replace(RESPONSE, content=report())
    for _ in range(2):
        state["usage_records"] = []
        result = await run(graph, state, ARGS)
        assert child(result)["report_status"] == "INVALID"
        assert child(result)["cost_micro_usd"] == 20000
        assert len(state["usage_records"]) == 1
        assert not state["research_sessions"]
    send.assert_awaited_once()
    assert "Reported measurement" not in json.dumps(store)


async def test_cancel_before_task_entry_releases_allocation():
    from packages.agent_runtime.subagent_contract import SubagentManager, SubagentTemplate

    runner = AsyncMock()
    manager = SubagentManager(
        templates=[SubagentTemplate("reader", "inherit", "read", ())],
        tool_catalog={},
        runner=runner,
        parent_budget_micro_usd=500000,
    )
    manager.spawn(template_id="reader", task="review")
    await manager.cancel_all()
    runner.assert_not_awaited()
    assert manager.remaining_budget_micro_usd == 500000


async def test_default_role_cannot_inherit_tool_through_catalog_alias():
    graph, state, send, _ = harness()
    definition = state["tool_definitions"]["search_knowledge"]
    state["tool_definitions"] = {
        "alias": definition,
        "search_knowledge": replace(definition, identity="private_read"),
    }
    result = await run(graph, state, ARGS)
    assert result.error_code == "INVALID_SUBAGENT_ROLE"
    send.assert_not_awaited()


async def test_conflicting_sibling_snippets_are_not_registered():
    from packages.agent_runtime.research_runtime import _register_evidence

    graph, state, _, _ = harness()
    state["effective_knowledge_snapshots"] = [dict(knowledge_base_id="kb", snapshot_id="bound")]
    first, second = retrieval("bound").data, retrieval("bound").data
    second["results"][0]["snippet"] = "accuracy 19.2%"
    output = {}
    _register_evidence(state, graph.run.id, [first, second, first], output, 4096)
    assert "research_evidence" not in output
    assert not state.get("rag_evidence_registry")


async def test_cancellation_between_model_and_read_never_dispatches():
    from packages.agent_runtime.research_subagents import ResearchSubagentOrchestrator

    _, state, _, _ = harness()
    cancelled = asyncio.Event()

    async def model(request):
        cancelled.set()
        return READ

    read = AsyncMock()
    worker = ResearchSubagentOrchestrator(
        parent_tools=state["tool_definitions"],
        model_call=model,
        tool_executor=read,
        cancel_event=cancelled,
    )
    result = await worker.execute(ARGS)
    assert child(result)["status"] == "CANCELLED"
    read.assert_not_awaited()


async def test_explicit_role_can_use_only_its_published_deferred_read():
    from packages.tools.contracts import ToolSourceKind

    graph, state, send, _ = harness()
    source = state["tool_definitions"].pop("search_knowledge")
    state["deferred_tools"] = {
        name: replace(source, identity=name, source_kind=ToolSourceKind.MCP)
        for name in ("ops.get_paper", "private.get_paper")
    }
    state["runtime"].pop("research_subagents")
    state["runtime"]["subagents"] = {
        "enabled": True,
        "templates": [
            dict(template_id="ops", system_prompt="Inspect.", allowed_tools=["ops.get_paper"])
        ],
    }
    args = {"subtasks": [dict(role="ops", objective=q) for q in ("Check load", "Check lag")]}
    result = await run(graph, state, args)
    assert result.data["orchestration_metrics"]["succeeded_count"] == 2
    assert all(
        [tool.name for tool in call.args[2].tools] == ["ops.get_paper"]
        for call in send.await_args_list
    )


async def test_nested_locator_cannot_supply_a_second_evidence_record():
    graph, state, send, _ = harness()
    state["effective_knowledge_snapshots"] = [dict(knowledge_base_id="kb", snapshot_id="bound")]
    result = retrieval("bound")
    result.data["results"][0]["locator"] = {"chunk_id": "fake", "text": "accuracy 91.2%"}
    graph._execute_published_read = AsyncMock(return_value=result)
    send.side_effect = [READ, replace(RESPONSE, content=report(refs=("fake",)))]
    row = child(await run(graph, state, ARGS))
    assert row["report_status"] == "INVALID"
    assert "fake" not in row["evidence_refs"]


async def test_checkpointed_ambiguous_send_stops_gateway_and_later_rounds():
    graph, state, send, budget = harness()
    checkpoint(graph, state)
    send.side_effect = [TimeoutError(), RESPONSE]
    for round_number in (1, 1, 2):
        state["model_round_count"] = round_number
        assert (await run(graph, state, ARGS)).error_code == "UNKNOWN_OUTCOME"
    send.assert_awaited_once()
    budget.reserve_attempt.assert_awaited_once()
    budget.mark_unknown_outcome.assert_awaited_once()
    assert len(state["usage_records"]) == 1
