"""Reconcile a synthetic approval while its Run budget is being settled."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.agent_runtime.run_budget_ledger import (
    RunBudgetAttemptKind,
    RunBudgetLedger,
    RunBudgetReservationBasis,
    RunBudgetSettlementEvidence,
)
from packages.approvals import ApprovalExecutionStatus as Status
from packages.approvals.reconciliation import ApprovalReconciliationService
from tests.integration.test_approval_reconcile import _read, _unknown_outcome
from tests.integration.test_approval_reconcile import pytestmark as pytestmark
from tests.integration.test_model_budget_gateway_m4 import db_resources as db_resources
from tests.integration.test_model_budget_gateway_m4 import migrated_database as migrated_database


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "conclusion,output,expected_failure",
    [
        (Status.CONFIRMED_SUCCEEDED, "Fallback answer", None),
        (Status.CONFIRMED_SUCCEEDED, None, "ACTION_CONFIRMED_RUN_INCOMPLETE"),
        (Status.CONFIRMED_NOT_EXECUTED, "Fallback answer", "CONFIRMED_NOT_EXECUTED"),
    ],
)
async def test_manual_replay_and_worker_wait_for_committed_bill(
    db_resources, conclusion, output, expected_failure
):
    _, factory = db_resources
    base, context, service, run, action = await _unknown_outcome(factory)
    worker = ApprovalReconciliationService(factory)
    ledger = RunBudgetLedger()
    scope = dict(workspace_id=base["workspace_id"], run_id=run.id)
    attempt = dict(**scope, attempt_identity="synthetic-primary")
    async with factory.begin() as session:
        current = await session.get(AgentRun, run.id)
        current.final_output = output
        await ledger.create_account(session, **scope, currency="CNY", limit_amount=Decimal("2"))
        await ledger.reserve(
            session,
            **attempt,
            attempt_kind=RunBudgetAttemptKind.MAIN_MODEL,
            amount=Decimal("1"),
            currency="CNY",
            reservation_basis=RunBudgetReservationBasis.CONSERVATIVE_MAXIMUM,
        )
        await ledger.mark_unknown_outcome(session, **attempt)

    async def declare(note):
        return await service.reconcile(
            context, action.id, conclusion=conclusion, manual=True, note=note
        )

    async def recover():
        return await worker.reconcile_run(context, run.id, checkpoint_exists=False)

    async def boundaries():
        async with factory() as session:
            return list(
                await session.scalars(
                    select(AgentRunEvent.event_type).where(
                        AgentRunEvent.workspace_id == base["workspace_id"],
                        AgentRunEvent.agent_run_id == run.id,
                        AgentRunEvent.payload["status"].as_string().in_(("SUCCEEDED", "FAILED")),
                    )
                )
            )

    first = await declare("first confirmation")
    assert first.execution_status == conclusion
    receipt = first.safe_result
    # Settlement holds the account and attempt locks. A separate reconciliation
    # must read the last committed state without waiting for either row.
    async with factory.begin() as session:
        await ledger.settle(
            session,
            **attempt,
            amount=Decimal("0.5"),
            currency="CNY",
            evidence=RunBudgetSettlementEvidence.PROVIDER_BILL,
            evidence_identity=f"synthetic-{uuid4().hex}",
        )
        async with asyncio.timeout(10):
            await declare("uncommitted bill")
            pending = await recover()
        assert pending.status == "NEEDS_ATTENTION" and pending.failure_code == run.failure_code
        assert pending.final_output == output and not pending.resume_pending
        assert await boundaries() == []

    # Competing rechecks after commit must converge on one terminal event.
    async with asyncio.timeout(10):
        await asyncio.gather(declare("after settlement"), recover())
    await declare("replay")
    stored, final, tickets, audits = await _read(factory, action.id, run.id, base["workspace_id"])
    assert stored.execution_status == conclusion and stored.execution_attempt_count == 1
    assert stored.safe_result == receipt and len(audits) == 1 and not tickets
    assert final.status == ("FAILED" if expected_failure else "SUCCEEDED")
    assert final.failure_code == expected_failure and not final.resume_pending
    assert final.final_output == (None if expected_failure else output)
    assert await boundaries() == ["run.failed" if expected_failure else "run.completed"]
