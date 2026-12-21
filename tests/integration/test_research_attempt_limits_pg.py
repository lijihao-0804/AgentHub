"""Research budget admission and replay using an isolated PostgreSQL ledger."""

from copy import deepcopy
from decimal import Decimal

import pytest
from sqlalchemy import select

from packages.agent_runtime.model_budget_adapter import RunBudgetAttemptAdapter
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.run_budget_ledger import RunBudgetAttempt, RunBudgetLedger
from packages.model_gateway.run_budget_adapter import AttemptCostUpperBound
from tests.integration.test_hidden_runtime_recovery import seed_run
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.support.ae6b_database_urls import require_isolated_test_database_url
from tests.unit.test_model_gateway_run_budget import FakePriceSource
from tests.unit.test_research_runtime import ARGS, harness

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

if TEST_DATABASE_URL:
    require_isolated_test_database_url(TEST_DATABASE_URL)


async def test_rejected_quote_leaves_no_attempt_and_exact_cap_can_replay(db_factory):
    _, run = await seed_run(db_factory)
    graph, state, send, _ = harness()
    graph.run = run
    graph.context.workspace_id = str(run.workspace_id)
    graph._checkpoint_active = True
    graph.execution_owner_token = None
    graph.service.session_factory = db_factory
    state["model_round_count"] = 1
    state["runtime"]["max_cost_micro_usd"] = 20_000
    state["usage_records"] = [
        {"cost": {"amount": Decimal("0"), "currency": "USD", "is_estimate": False}}
    ]
    initial = deepcopy(state)
    async with db_factory.begin() as session:
        await RunBudgetLedger().create_account(
            session,
            workspace_id=run.workspace_id,
            run_id=run.id,
            currency="USD",
            limit_amount=Decimal("1"),
        )
    prices = FakePriceSource(AttemptCostUpperBound(Decimal("0.03"), "USD", "test"))

    def factory(run, number):
        return RunBudgetAttemptAdapter(
            db_factory,
            workspace_id=run.workspace_id,
            run_id=run.id,
            call_identity=f"round-{number}",
            price_source=prices,
        )

    graph.service.model_attempt_budget_factory = factory
    query = select(RunBudgetAttempt.status).where(RunBudgetAttempt.run_id == run.id)
    await execute_research_subagents(graph, state, ARGS)
    send.assert_not_awaited()
    async with db_factory() as session:
        assert not (await session.scalars(query)).all()
    prices.quote = AttemptCostUpperBound(Decimal("0.02"), "USD", "test")
    for replay in (state, state, initial):
        result = await execute_research_subagents(graph, replay, ARGS)
        assert result.data["subagent_results"][0]["status"] == "SUCCEEDED"
        assert len(replay["usage_records"]) == 2
        assert replay["usage_records"][1]["cost"]["amount"] == Decimal("0.02")
    send.assert_awaited_once()
    assert len(prices.calls) == 2
    async with db_factory() as session:
        assert (await session.scalars(query)).all() == ["RESERVED"]
