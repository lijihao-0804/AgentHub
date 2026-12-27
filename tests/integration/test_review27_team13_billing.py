"""Dedicated PostgreSQL checks for verified Run bills and tighter HOLDOUT policies."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest

from packages.agent_runtime.run_budget_ledger import RunBudgetLedger, RunBudgetLedgerError
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.history.holdout import FORMAL_HOLDOUT_RELEASE_CYCLE
from packages.evaluation.history.holdout_service import HoldoutBudgetService
from scripts.reconcile_case_budget import VerifiedBillLine, reconcile
from tests.integration.test_run_budget_ledger_m4 import (
    _create_account,
    _reserve,
    _seed_tenant,
    db_resources,
    migrated_database,
    pytestmark,
)

__all__ = ["db_resources", "migrated_database", "pytestmark"]


@pytest.mark.asyncio
async def test_team13_one_final_bill_releases_ordinary_hold_once(db_resources):
    _, factory = db_resources
    tenant = await _seed_tenant(factory)
    ledger = RunBudgetLedger()
    await _create_account(factory, ledger, tenant, limit_amount=Decimal(1))
    await _reserve(factory, ledger, tenant, attempt_identity="main", amount=Decimal(1))
    line = VerifiedBillLine(
        workspace_id=tenant.workspace_id,
        agent_run_id=tenant.run_id,
        attempt_identity="main",
        bill_line_reference=f"synthetic:{uuid4()}:one",
        billed_amount="0.04",
        currency="CNY",
        scope="RUN",
    )

    async def post(allocation):
        async with factory.begin() as session:
            return await reconcile(session, allocation)

    for change in ({"scope": None}, {"currency": "USD"}):
        with pytest.raises(RunBudgetLedgerError):
            await post(line.model_copy(update=change))
    results = await asyncio.gather(post(line), post(line))
    assert sorted(r["posted"] for r in results) == [False, True]
    for result in results:
        assert Decimal(result["reserved_amount"]) == 0
        assert Decimal(result["available_amount"]) == Decimal("0.96")
        assert Decimal(result["settled_amount"]) == Decimal("0.04")
    with pytest.raises(RunBudgetLedgerError) as changed:
        await post(line.model_copy(update={"billed_amount": "0.03"}))
    assert changed.value.code == "RUN_BUDGET_SETTLEMENT_CONFLICT"


@pytest.mark.asyncio
async def test_team13_stricter_exposure_limit_serializes_without_lowering_shared_cap(db_resources):
    _, factory = db_resources
    tenant = await _seed_tenant(factory)
    dataset = uuid4()

    async def consume(limit):
        async with factory.begin() as session:
            budget = await HoldoutBudgetService(session).reserve(
                workspace_id=tenant.workspace_id,
                dataset_version_id=dataset,
                release_cycle=FORMAL_HOLDOUT_RELEASE_CYCLE,
                max_exposures=limit,
                existing_used_exposures=0,
                created_by=tenant.user_id,
            )
            return budget.used_exposures, budget.max_exposures

    assert await consume(4) == (1, 4)
    results = await asyncio.gather(consume(2), consume(2), return_exceptions=True)
    assert (2, 4) in results
    refused = next(r for r in results if isinstance(r, AgentHubError))
    assert refused.code == "EVALUATION_HOLDOUT_BUDGET_EXHAUSTED"
    assert await consume(4) == (3, 4)
