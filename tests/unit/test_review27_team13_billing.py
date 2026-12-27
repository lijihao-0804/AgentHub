"""Offline currency, admission and reconciliation contracts for review group 13."""

from dataclasses import replace
from decimal import ROUND_UP, Decimal, localcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.runtime_projection import (
    _aggregate_usage,
    _cost_guard_failure,
    _usage_step_metadata,
)
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.holdout import EvaluationHoldoutBudget
from packages.evaluation.history.holdout_service import HoldoutBudgetService
from packages.evaluation.pricing import (
    ModelCallAttempt,
    build_frozen_pricing_chain,
    price_aggregate_usage,
    price_model_attempts,
)
from packages.evaluation.runner import (
    ExperimentRunner,
    _case_fits,
    _CostPlan,
    _parse_run_execution_policy,
)
from packages.evaluation.scoring.budget import CostEntry, aggregate_budget
from packages.model_gateway.contracts import CostEstimate
from scripts.reconcile_case_budget import VerifiedBillLine
from tests.unit.test_eval07_runner import harness
from tests.unit.test_hidden_official_pricing_contract import _plan, _pricing
from tests.unit.test_research_default_meter import ordinary
from tests.unit.test_research_runtime import ARGS, RESPONSE

__all__ = ["harness"]


@pytest.mark.asyncio
async def test_team13_refuse_before_interactive_prepare(harness, monkeypatch):
    runner, db, execute = harness
    db.value.budget_policy = {"max_cost_amount": "1", "max_cost_currency": "CNY"}
    case = db.add()
    plan = _CostPlan("CNY", {case.dataset_item_id: Decimal("0.40")})
    monkeypatch.setattr(runner, "_validate_execution_plan", AsyncMock(return_value=plan))
    monkeypatch.setattr(runner, "claim_case", AsyncMock(return_value=case))
    monkeypatch.setattr(runner, "_run_usage", AsyncMock(return_value=(Decimal("0.61"), 3)))
    prepare = AsyncMock()
    monkeypatch.setattr(runner, "_prepare_driver", prepare)
    await execute()
    prepare.assert_not_called()
    assert db.statuses() == ["FAILED"]
    failure = db.connection.exec_driver_sql(f"SELECT failure_code FROM {db.runs}").scalar()
    assert failure == "EVALUATION_RUN_MAX_COST_AMOUNT"


def test_team13_mixed_fallback_retains_both_native_subtotals():
    plan = _plan()
    prices = [_pricing(plan.primary, currency="CNY"), _pricing(plan.fallbacks[0])]
    attempts = [
        ModelCallAttempt("generation", p.provider, p.model, 1, 0, attempt_status="SUCCEEDED")
        for p in prices
    ]
    result = price_model_attempts(attempts, plan, prices, collection_complete=True)
    assert result.amount is None and result.unavailable_reason == "MIXED_CURRENCIES"
    assert dict(result.native_subtotals) == {"CNY": Decimal("0.000001"), "USD": Decimal("0.000001")}


def test_team13_native_components_survive_incomparable_total():
    summary = aggregate_budget(
        [
            CostEntry("agent", Decimal("0.1"), currency="CNY"),
            CostEntry("agent", Decimal("0.2"), currency="CNY"),
            CostEntry("agent", Decimal("0.9"), currency="USD"),
            CostEntry("judge", Decimal("0.1")),
            CostEntry("external_tool", None, currency="USD"),
        ]
    )
    assert summary.total is None and summary.currency is None
    assert summary.by_currency == {
        "CNY": {"agent": Decimal("0.3")},
        "USD": {"agent": Decimal("0.9")},
    }
    assert summary.totals["agent"] is None and summary.totals["judge"] is None
    assert summary.unknown_categories == ["external_tool", "judge"]


@pytest.mark.parametrize("value", [None, "NaN", "Infinity", "-1"])
def test_team13_invalid_amount_cannot_be_counted_as_zero(value):
    rows = [{"cost": {"currency": "USD", "amount": value, "is_estimate": True}}]
    assert _aggregate_usage(rows)["total_cost_amount"] is None
    assert _cost_guard_failure(rows, 1) == "AGENT_COST_UNMEASURABLE"


@pytest.mark.asyncio
async def test_team13_no_implicit_usd_exchange_after_research_call():
    graph, state, send = ordinary()
    receipt = CostEstimate(Decimal("0.02000001"), "CNY", False)
    send.return_value = replace(RESPONSE, cost_estimate=receipt)
    result = await execute_research_subagents(graph, state, ARGS)
    worker = result.data["subagent_results"][0]
    assert worker["status"] == "SUCCEEDED" and worker["cost_micro_usd"] is None
    assert result.data["orchestration_metrics"]["total_cost_micro_usd"] is None
    assert _usage_step_metadata(send.return_value)["cost_amount"] == "0.02000001"
    assert _aggregate_usage(graph.usage_records)["total_cost_amount"] == receipt.amount
    assert _cost_guard_failure(graph.usage_records, 1) == "AGENT_COST_UNMEASURABLE"


@pytest.mark.parametrize("cache,known", [(None, True), ("1", True), ("0.5", False), ("0", False)])
def test_team13_cache_split_requires_evidence_only_with_a_differential(cache, known):
    plan = _plan(fallback=False)
    price = _pricing(plan.primary)
    price.cached_input_price_per_1m = Decimal(cache) if cache is not None else None
    usage = dict(input_tokens=2, output_tokens=3, cached_tokens=None)
    quote = price_aggregate_usage(price, **usage)
    attempt = ModelCallAttempt(
        "generation", price.provider, price.model, **usage, attempt_status="SUCCEEDED"
    )
    priced = price_model_attempts([attempt], plan, [price], collection_complete=True)
    assert quote.amount == priced.amount == (Decimal("0.000008") if known else None)


def test_team13_round_once_after_all_attempts():
    plan = _plan(fallback=False)
    price = _pricing(plan.primary, input_price="0.005")
    attempt = ModelCallAttempt(
        "generation", price.provider, price.model, 1, 0, attempt_status="SUCCEEDED"
    )
    with localcontext() as ctx:
        ctx.rounding = ROUND_UP
        assert (
            price_aggregate_usage(price, input_tokens=1, output_tokens=0, cached_tokens=None).amount
            == 0
        )
        result = price_model_attempts([attempt, attempt], plan, [price], collection_complete=True)
        assert result.amount == Decimal("0.00000001")


@pytest.mark.parametrize(
    "component", ["judge_pricing", "interactive_simulator", "interactive_layer2", "fallback"]
)
@pytest.mark.asyncio
async def test_team13_frozen_amount_checks_every_currency_without_rewriting_history(component):
    plan = _plan()
    primary = _pricing(plan.primary, currency="CNY")
    second = _pricing(plan.fallbacks[0], currency="USD" if component == "fallback" else "CNY")
    variant = SimpleNamespace(
        pricing_snapshot_id=primary.id,
        pricing_snapshot_hash=primary.content_hash,
        variant_metadata=build_frozen_pricing_chain({}, plan, [primary, second]),
    )
    experiment = SimpleNamespace(
        workspace_id=primary.workspace_id,
        budget_policy={"max_cost_amount": "1"},
        evaluator_manifest={},
    )
    db = SimpleNamespace(scalars=AsyncMock(return_value=[primary, second]))
    if component != "fallback":
        assert await ExperimentService._budget_currency(db, experiment, [variant]) == "CNY"
        extra = _pricing(plan.primary, currency="USD")
        ref = {"pricing_id": str(extra.id), "pricing_hash": extra.content_hash}
        experiment.evaluator_manifest[component] = [ref] if component == "judge_pricing" else ref
        db.scalars.return_value = [primary, second, extra]
    with pytest.raises(AgentHubError) as rejected:
        await ExperimentService._budget_currency(db, experiment, [variant])
    assert rejected.value.code == "EVALUATION_BUDGET_POLICY_INVALID"
    assert experiment.budget_policy == {"max_cost_amount": "1"}


@pytest.mark.asyncio
async def test_team13_unsettled_hold_wins_for_admission_and_is_not_double_counted():
    item = uuid4()
    policy = _parse_run_execution_policy(
        {"max_cost_amount": "1", "max_cost_currency": "CNY"}, settings=SimpleNamespace()
    )
    policy = replace(policy, interactive_caps={item: Decimal("0.3")})
    db = SimpleNamespace(
        execute=AsyncMock(return_value=[(Decimal("0.04"), "CNY", 10, True, Decimal("0.71"))])
    )
    cost, tokens = await ExperimentRunner._run_usage(
        None, db, run_id=uuid4(), currencies={"CNY"}, check_reservations=True
    )
    assert (cost, tokens) == (Decimal("0.71"), 10)
    assert not _case_fits(policy, item, cost)
    assert _case_fits(policy, item, Decimal("0.70"))
    assert not _case_fits(policy, item, None)
    assert not _case_fits(replace(policy, max_cost_currency="USD"), item, Decimal(0))
    cost, _ = await ExperimentRunner._run_usage(
        None, db, run_id=uuid4(), currencies={"USD"}, check_reservations=True
    )
    assert cost is None


def test_team13_import_requires_explicit_ordinary_scope_and_keeps_case_contract():
    data = dict(
        workspace_id=uuid4(),
        agent_run_id=uuid4(),
        attempt_identity="one",
        bill_line_reference="synthetic-line",
        currency="USD",
        billed_amount="0.04",
    )
    assert VerifiedBillLine(scope="RUN", **data).currency == "USD"
    with pytest.raises(ValidationError):
        VerifiedBillLine(**data)
    with pytest.raises(ValidationError):
        VerifiedBillLine(scope="RUN", case_id=uuid4(), turn_index=0, **data)


@pytest.mark.asyncio
async def test_team13_holdout_actual_conditional_update_respects_narrower_limit():
    with create_engine("sqlite://").begin() as conn, Session(conn) as session:
        EvaluationHoldoutBudget.__table__.create(conn)
        db = SimpleNamespace(
            execute=AsyncMock(side_effect=session.execute),
            scalar=AsyncMock(side_effect=session.scalar),
        )
        service = HoldoutBudgetService(db)
        identity = dict(
            workspace_id=uuid4(), dataset_version_id=uuid4(), release_cycle="FORMAL_HOLDOUT"
        )
        await service.reserve(
            **identity, max_exposures=3, existing_used_exposures=0, created_by=uuid4()
        )
        with pytest.raises(AgentHubError) as exhausted:
            await service.reserve(
                **identity, max_exposures=1, existing_used_exposures=1, created_by=uuid4()
            )
        assert exhausted.value.code == "EVALUATION_HOLDOUT_BUDGET_EXHAUSTED"
        budget = await service.consume(**identity, requested_limit=2)
        assert (budget.used_exposures, budget.max_exposures) == (2, 3)
