"""Physical send boundaries for capped research, including durable quote rollback."""

import asyncio
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.model_budget_adapter import RunBudgetAttemptAdapter
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.research_subagents import delegate_research_subtasks_definition
from packages.agent_runtime.runtime_projection import _cost_guard_failure
from packages.model_gateway.run_budget_adapter import AttemptCostUpperBound
from tests.unit.test_model_gateway_run_budget import (
    FakePriceSource,
    FakeRunBudgetLedger,
    FakeSessionFactory,
)
from tests.unit.test_research_default_meter import ordinary
from tests.unit.test_research_runtime import ARGS, RESPONSE, TASK, harness
from tests.unit.test_runtime_rag_evidence_projection import _model_graph, _observation_state

pytestmark = pytest.mark.asyncio


def durable(quote):
    graph, state, send, _ = harness()
    sessions = FakeSessionFactory()
    ledger = FakeRunBudgetLedger()
    source = FakePriceSource(quote)

    def factory(run, number):
        return RunBudgetAttemptAdapter(
            sessions,
            workspace_id=run.workspace_id,
            run_id=run.id,
            call_identity=f"round-{number}",
            price_source=source,
            ledger=ledger,
        )

    graph.service.model_attempt_budget_factory = factory
    return graph, state, send, ledger, sessions


@pytest.mark.parametrize("key", ["research_subagents", "subagents"])
async def test_custom_delegation_ceiling_requires_quote_without_run_cap(key):
    graph, state, send = ordinary()
    cfg = state["runtime"].pop("research_subagents")
    cfg["parent_budget_micro_usd"] = 500_000
    state["runtime"][key] = cfg
    result = await execute_research_subagents(graph, state, ARGS)
    assert result.error_code == "RESEARCH_BUDGET_UNAVAILABLE"
    send.assert_not_awaited()
    cfg["worker_attempt_upper_bound_micro_usd"] = 500_000
    send.return_value = replace(RESPONSE, cost_estimate=None)
    result = await execute_research_subagents(graph, state, ARGS)
    assert result.data["subagent_results"][0]["cost_micro_usd"] == 500_000
    send.assert_awaited_once()


async def test_materialized_default_allocation_remains_unbounded():
    graph, state, send = ordinary()
    state["runtime"]["research_subagents"]["parent_budget_micro_usd"] = 2_000_000
    send.return_value = replace(RESPONSE, cost_estimate=None)
    result = await execute_research_subagents(graph, state, ARGS)
    assert result.data["subagent_results"][0]["status"] == "SUCCEEDED"
    assert graph.usage_records[0]["cost"] is None


@pytest.mark.parametrize(
    "amount,currency,limit",
    [
        ("0.05", "USD", 10_000),
        ("0.5000001", "USD", 800_000),
        ("0.01", "EUR", 800_000),
        (None, "USD", 800_000),
    ],
)
async def test_reject_inside_quote_transaction_without_hold(amount, currency, limit):
    quote = AttemptCostUpperBound(Decimal(amount), currency, "test") if amount else None
    graph, state, send, ledger, sessions = durable(quote)
    state["runtime"]["max_cost_micro_usd"] = limit
    result = await execute_research_subagents(graph, state, ARGS)
    assert result.data["subagent_results"][0]["status"] == "FAILED"
    assert "rollback" in sessions.events and "commit" not in sessions.events
    assert not ledger.reserve_calls and not ledger.unknown_calls
    assert not state["usage_records"]
    send.assert_not_awaited()


async def test_sibling_inflight_hold_rejects_second_quote_before_commit():
    graph, state, send, ledger, sessions = durable(
        AttemptCostUpperBound(Decimal("0.05"), "USD", "test")
    )
    state["runtime"]["max_cost_micro_usd"] = 60_000

    async def slow(*args):
        await asyncio.sleep(0.02)
        return RESPONSE

    send.side_effect = slow
    args = {"subtasks": [TASK, {**TASK, "objective": "Different question"}]}
    await execute_research_subagents(graph, state, args)
    assert len(ledger.reserve_calls) == send.await_count == 1
    assert "rollback" in sessions.events and not ledger.unknown_calls


@pytest.mark.parametrize("dispatch", [True, False])
async def test_deadline_distinguishes_inflight_send_from_preflight(dispatch):
    graph, state, send, budget = harness()
    cfg = state["runtime"]["research_subagents"]
    cfg["per_worker_timeout_seconds"] = 0.1

    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    if dispatch:
        send.side_effect = blocked
    else:
        budget.reserve_attempt.side_effect = blocked
    result = await execute_research_subagents(graph, state, ARGS)
    assert result.error_code == ("UNKNOWN_OUTCOME" if dispatch else None)
    assert result.data["subagent_results"][0]["status"] == (
        "UNKNOWN_OUTCOME" if dispatch else "FAILED"
    )
    assert result.data["orchestration_metrics"]["timed_out_count"] == 1
    assert send.await_count == budget.mark_unknown_outcome.await_count == int(dispatch)
    if dispatch:
        parent = _model_graph(request_sink=[])
        parent.step = AsyncMock()
        previous = _observation_state(
            parent, definition=delegate_research_subtasks_definition(), payload={"data": {}}
        )
        previous["executed_observations"]["call-1"] = result
        update = await parent.observation(previous)
        assert update["run_status"] == "NEEDS_ATTENTION"
        assert update["failure_code"] == "UNKNOWN_OUTCOME"


async def test_durable_timeout_cannot_be_hidden_by_later_response():
    graph, state, send, budget = harness()
    send.side_effect = [TimeoutError(), RESPONSE]
    result = await execute_research_subagents(graph, state, ARGS)
    assert result.error_code == "UNKNOWN_OUTCOME"
    assert len(graph.usage_records) == 2
    assert not state["research_sessions"]
    budget.mark_unknown_outcome.assert_awaited_once()


@pytest.mark.parametrize("cap", [None, 50_000])
async def test_price_breach_fences_parent_and_subsequent_delegation(cap):
    graph, state, send = ordinary(cap, 10_000)
    await execute_research_subagents(graph, state, ARGS)
    assert graph.usage_records[0]["cost"]["amount"] == Decimal("0.02")
    assert _cost_guard_failure(graph.usage_records, cap) == "AGENT_COST_LIMIT_EXCEEDED"
    requests = []
    parent = _model_graph(request_sink=requests)
    parent.step = AsyncMock()
    state["runtime"]["max_steps"] = 4
    stopped = await parent.model(state)
    assert stopped == {"failure_code": "AGENT_COST_LIMIT_EXCEEDED", "run_status": "NEEDS_ATTENTION"}
    assert not requests
    await execute_research_subagents(graph, state, ARGS)
    send.assert_awaited_once()
