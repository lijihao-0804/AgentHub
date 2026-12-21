"""MA-01 ordinary API metering using the offline gateway fixture."""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.run_budget_ledger import RunBudgetAccount
from packages.agent_runtime.runtime_projection import _aggregate_usage
from packages.model_gateway.contracts import CostEstimate
from packages.model_gateway.pilot_budget_models import SupportPilotBudget, SupportPilotRun
from tests.unit.test_research_runtime import ARGS, RESPONSE, TASK, harness

pytestmark = pytest.mark.asyncio
BOUND = "worker_attempt_upper_bound_micro_usd"


def ordinary(limit=None, upper=None):
    graph, state, send, _ = harness()
    graph.service.model_attempt_budget_factory = None
    state["runtime"]["max_cost_micro_usd"] = limit
    if upper is not None:
        state["spec"].runtime["research_subagents"][BOUND] = upper
    return graph, state, send


@pytest.mark.parametrize("currency", ["USD", "EUR", None])
@pytest.mark.parametrize("upper", [None, 50000])
async def test_uncapped_receipt(currency, upper):
    graph, state, send = ordinary(upper=upper)
    cost = CostEstimate(Decimal("0.02"), currency, False) if currency else None
    send.return_value = replace(RESPONSE, cost_estimate=cost)
    result = await execute_research_subagents(graph, state, ARGS)
    child = result.data["subagent_results"][0]
    assert child["status"] == "SUCCEEDED"
    usd = 20000 if currency == "USD" else None
    assert child["cost_micro_usd"] == usd
    assert result.data["orchestration_metrics"]["total_cost_micro_usd"] == usd
    assert graph.usage_records is state["usage_records"]
    totals = _aggregate_usage(graph.usage_records)
    assert totals["total_tokens"] == 11
    assert totals["total_cost_amount"] == (cost.amount if cost else None)
    assert totals["cost_currency"] == currency
    assert totals["cost_is_estimate"] is (False if currency else None)


@pytest.mark.parametrize("upper", [None, True, -1, 0, "50000", 1.5, 50001])
async def test_cap_requires_frozen_bound_that_fits(upper):
    graph, state, send = ordinary(50000, upper)
    state["runtime"] = {"context_budget": {}, "research_subagents": {BOUND: 20000}}
    await execute_research_subagents(graph, state, ARGS)
    send.assert_not_awaited()


@pytest.mark.parametrize("limit, sends", [(99999, 1), (100000, 2)])
async def test_retry_requires_another_hold(limit, sends):
    graph, state, send = ordinary(limit, 50000)
    send.side_effect = [TimeoutError(), RESPONSE]
    await execute_research_subagents(graph, state, ARGS)
    assert send.await_count == sends
    assert graph.usage_records[0]["cost"]["amount"] == Decimal("0.05")
    assert len(graph.usage_records) == sends


async def test_concurrent_siblings_share_existing_parent_spend():
    graph, state, send = ordinary(100000, 50000)
    state["usage_records"].append(
        {"cost": {"amount": Decimal("0.01"), "currency": "USD", "is_estimate": False}}
    )

    async def slow(*args):
        await asyncio.sleep(0.01)
        return RESPONSE

    send.side_effect = slow
    args = {"subtasks": [TASK, {**TASK, "objective": "Other"}]}
    await execute_research_subagents(graph, state, args)
    send.assert_awaited_once()
    assert _aggregate_usage(graph.usage_records)["total_cost_amount"] == Decimal("0.03")


@pytest.mark.parametrize("account", [RunBudgetAccount, SupportPilotBudget, SupportPilotRun])
async def test_protected_run_without_factory_is_closed(account):
    graph, state, send = ordinary(upper=50000)
    session = SimpleNamespace(
        get=AsyncMock(side_effect=lambda cls, key: object() if cls is account else None)
    )
    graph.service.session_factory = lambda: nullcontext(session)
    await execute_research_subagents(graph, state, ARGS)
    send.assert_not_awaited()
    assert any(call.args[0] is account for call in session.get.await_args_list)


@pytest.mark.parametrize("kind", ["pilot", "prebound", "invalid"])
async def test_no_downgrade_to_local_meter(kind):
    graph, state, send, budget = harness()
    state["runtime"]["research_subagents"][BOUND] = 50000
    if kind == "pilot":
        budget.supports_pilot_budget = True
    elif kind == "prebound":
        graph.service.model_attempt_budget_factory = None
        graph.service.model_gateway_factory(None).attempt_budget = budget
    else:
        graph.service.model_attempt_budget_factory = lambda *_: None
    await execute_research_subagents(graph, state, ARGS)
    send.assert_not_awaited()


async def test_bound_violation_fails_but_keeps_actual_receipt():
    graph, state, send = ordinary(50000, 10000)
    result = await execute_research_subagents(graph, state, ARGS)
    send.assert_awaited_once()
    assert result.data["subagent_results"][0]["status"] == "FAILED"
    assert graph.usage_records[0]["attempt_status"] == "FAILED"
    assert _aggregate_usage(graph.usage_records)["total_cost_amount"] == Decimal("0.02")
    await execute_research_subagents(graph, state, ARGS)
    send.assert_awaited_once()


async def test_capped_unpriced_response_retains_hold_and_usage():
    graph, state, send = ordinary(50000, 50000)
    session = SimpleNamespace(get=AsyncMock(return_value=None))
    graph.service.session_factory = lambda: nullcontext(session)
    send.return_value = replace(RESPONSE, cost_estimate=None)
    await execute_research_subagents(graph, state, ARGS)
    totals = _aggregate_usage(graph.usage_records)
    assert totals["total_tokens"] == 11
    assert totals["total_cost_amount"] == Decimal("0.05")
    assert totals["cost_is_estimate"] is True
    await execute_research_subagents(graph, state, ARGS)
    send.assert_awaited_once()


async def test_uncapped_retry_does_not_report_partial_total():
    graph, state, send = ordinary()
    send.side_effect = [TimeoutError(), RESPONSE]
    result = await execute_research_subagents(graph, state, ARGS)
    assert [r["attempt_status"] for r in graph.usage_records] == ["FAILED", "SUCCEEDED"]
    assert graph.usage_records[0]["cost"] is None
    assert graph.usage_records[1]["cost"]["amount"] == Decimal("0.02")
    assert _aggregate_usage(graph.usage_records)["total_cost_amount"] is None
    assert result.data["orchestration_metrics"]["total_cost_micro_usd"] is None
