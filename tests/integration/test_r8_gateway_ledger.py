"""An unpriced receipt retains its hold until an explicit provider bill."""

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.model_budget_adapter import RunBudgetAttemptAdapter
from packages.agent_runtime.run_budget_ledger import (
    RunBudgetAttempt,
    RunBudgetLedger,
    RunBudgetLedgerError,
    RunBudgetSettlementEvidence,
)
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.run_budget_adapter import AttemptCostUpperBound, ModelAttemptBudgetError
from tests.integration.test_model_budget_gateway_m4 import (
    db_resources as db_resources,
)
from tests.integration.test_model_budget_gateway_m4 import (
    migrated_database,  # noqa: F401
)
from tests.integration.test_model_budget_gateway_m4 import (
    pytestmark as pytestmark,
)
from tests.integration.test_summary_budget_bridge_m4 import _create_account, _seed_tenant
from tests.unit.test_model_gateway_run_budget import (
    FakePriceSource,
    RecordingProvider,
    context_for,
    request,
    response,
    setup_chain,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_missing_usage_blocks_next_round_until_verified_bill(db_resources, stream):
    _, factory = db_resources
    tenant = await _seed_tenant(factory, label=f"r8-{uuid4().hex}")
    ledger = RunBudgetLedger()
    await _create_account(factory, ledger, tenant, amount=Decimal("1"))
    _, repository, profiles = setup_chain()
    repository.credential.workspace_id = tenant.workspace_id
    for profile in profiles:
        profile.workspace_id = tenant.workspace_id
    context = context_for(tenant.workspace_id)
    events = []
    provider = RecordingProvider(events)
    provider.complete_outcomes = {"primary": [response("primary"), response("primary")]}
    provider.stream_outcomes = {"primary": [response("primary"), response("primary")]}
    key = dict(workspace_id=tenant.workspace_id, run_id=tenant.run_id)

    async def invoke(identity):
        budget = RunBudgetAttemptAdapter(
            factory,
            **key,
            call_identity=identity,
            price_source=FakePriceSource(AttemptCostUpperBound(Decimal("1"), "CNY", "fixture")),
        )
        gateway = ModelGatewayService(repository, provider, attempt_budget=budget)
        if stream:
            chunks = [e async for e in gateway.stream(context, profiles[0].id, request())]
            return chunks[-1].response
        return await gateway.generate(context, profiles[0].id, request())

    result = await invoke("round-1")
    assert result.usage is None and result.cost_estimate is None
    async with factory() as session:
        account = await ledger.get_account(session, **key)
        assert account.reserved_amount == 1 and account.available_amount == 0
        attempt = (
            await session.scalars(
                select(RunBudgetAttempt).where(RunBudgetAttempt.run_id == tenant.run_id)
            )
        ).one()
        assert attempt.status == "RESERVED" and attempt.settlement_amount is None
        bill = dict(
            **key,
            attempt_identity=attempt.attempt_identity,
            amount=Decimal("0"),
            currency="CNY",
            evidence_identity="bill-r8",
        )

    with pytest.raises(RunBudgetLedgerError) as rejected:
        async with factory.begin() as session:
            await ledger.settle(
                session, **bill, evidence=RunBudgetSettlementEvidence.RESPONSE_ESTIMATE
            )
    assert rejected.value.code == "RUN_BUDGET_FINAL_SETTLEMENT_REQUIRES_PROVIDER_BILL"
    with pytest.raises(ModelAttemptBudgetError) as blocked:
        await invoke("round-2")
    assert blocked.value.code == "RUN_BUDGET_INSUFFICIENT_FUNDS"
    assert len(events) == 1
    async with factory.begin() as session:
        settled = await ledger.settle(
            session, **bill, evidence=RunBudgetSettlementEvidence.PROVIDER_BILL
        )
        assert settled.account.available_amount == 1
    assert (await invoke("round-2")).content == "primary"
    assert len(events) == 2
