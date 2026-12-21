"""R1/R4: a resumed write must still have authority when it reaches the executor."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.approvals import Approval, ApprovalDecisionStatus
from packages.approvals.reconciliation import ApprovalReconciliationService
from packages.tools.models import Ticket
from tests.integration.test_approval_resume_and_binding_safety import (
    _seed_approval,
    _service,
    _waiting_approval,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as db_factory,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as migrated_database,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("AGENTHUB_TEST_DATABASE_URL"), reason="isolated PostgreSQL required"
    ),
]


async def _approved_write(db_factory):
    base, gateway = await _seed_approval(db_factory)
    ctx, service, waiting, approval = await _waiting_approval(db_factory, base, gateway)
    await service.approval_service.decide(
        ctx, approval.id, decision=ApprovalDecisionStatus.APPROVED
    )
    return ctx, service, gateway, waiting.run_id, approval.id


async def test_successful_dispatch_records_start(db_factory):
    ctx, service, _, run_id, approval_id = await _approved_write(db_factory)
    result = await service.resume(ctx, run_id=run_id, approval_id=approval_id)
    assert result.status == "SUCCEEDED", result.failure_code
    async with db_factory() as session:
        action = await session.get(Approval, approval_id)
        assert action.execution_status == "SUCCEEDED"
        assert action.execution_attempt_count == 1
        assert action.dispatch_started_at is not None
        assert action.claimed_at <= action.dispatch_started_at
        tickets = await session.scalars(
            select(Ticket.id).where(Ticket.workspace_id == action.workspace_id)
        )
        assert tickets.one() is not None


@pytest.mark.parametrize(
    ("interruption", "expected_run", "expected_action"),
    [
        ("cancel_before_claim", "CANCELLED", "NOT_STARTED"),
        ("cancel_after_claim", "CANCELLED", "FAILED"),
        ("cancel_before_executor", "CANCELLED", "FAILED"),
        ("fence_after_claim", "NEEDS_ATTENTION", "UNKNOWN_OUTCOME"),
    ],
)
async def test_resume_loses_dispatch_authority(
    db_factory, monkeypatch, interruption, expected_run, expected_action
):
    ctx, service, gateway, run_id, approval_id = await _approved_write(db_factory)
    executor = service.action_runtime.registry.resolve("create_ticket")
    dispatch = AsyncMock(wraps=executor.execute)
    monkeypatch.setattr(executor, "execute", dispatch)

    before_claim = interruption == "cancel_before_claim"
    paused, release = asyncio.Event(), asyncio.Event()
    claim = service.approval_service.claim_execution

    async def gated_claim(*args, **kwargs):
        if before_claim:
            paused.set()
            await release.wait()
        result = await claim(*args, **kwargs)
        if not before_claim:
            paused.set()
            await release.wait()
        return result

    if interruption == "cancel_before_executor":
        authorize = service.approval_service.authorize_dispatch

        async def gated_dispatch(*args, **kwargs):
            if kwargs["consume"]:
                paused.set()
                await release.wait()
            return await authorize(*args, **kwargs)

        monkeypatch.setattr(service.approval_service, "authorize_dispatch", gated_dispatch)
    else:
        monkeypatch.setattr(service.approval_service, "claim_execution", gated_claim)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        resumed = tasks.create_task(service.resume(ctx, run_id=run_id, approval_id=approval_id))
        await paused.wait()
        # Observe committed state from outside the suspended graph. Only the clock
        # is simulated. Reconciliation itself must fence the original owner.
        async with db_factory.begin() as session:
            run = await session.get(AgentRun, run_id, with_for_update=True)
            action = await session.get(Approval, approval_id)
            assert run.status == "RUNNING" and run.execution_owner
            assert run.execution_lease_expires_at > datetime.now(UTC)
            assert action.execution_status == ("NOT_STARTED" if before_claim else "CLAIMED")
            assert action.dispatch_started_at is None
            if interruption == "fence_after_claim":
                run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)

        if interruption == "fence_after_claim":
            worker = ApprovalReconciliationService(db_factory)
            fenced = await worker.reconcile_run(ctx, run_id, checkpoint_exists=False)
            assert fenced.execution_owner is None and fenced.status == "NEEDS_ATTENTION"
            async with db_factory() as session:
                action = await session.get(Approval, approval_id)
                assert action.execution_status == "UNKNOWN_OUTCOME"
                assert action.failure_code == "ACTION_OUTCOME_UNKNOWN"
        else:
            cancelled = await _service(db_factory, gateway).cancel(ctx, run_id=run_id)
            assert cancelled.status == "CANCEL_REQUESTED"
        release.set()

    dispatch.assert_not_called()
    async with db_factory() as session:
        run = await session.get(AgentRun, run_id)
        action = await session.get(Approval, approval_id)
        assert resumed.result().status == run.status == expected_run
        assert run.execution_owner is None and run.execution_lease_expires_at is None
        assert not run.resume_pending
        assert action.decision_status == "APPROVED"
        assert action.execution_status == expected_action
        assert action.dispatch_started_at is None
        assert action.execution_attempt_count == (0 if before_claim else 1)
        if interruption == "fence_after_claim":
            assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
            assert action.failure_code == "ACTION_OUTCOME_UNKNOWN"
        else:
            assert run.failure_code != "ACTION_CLAIM_LOST"
            if not before_claim:
                assert action.failure_code == "ACTION_NOT_DISPATCHED"
        assert (
            await session.scalar(select(Ticket.id).where(Ticket.workspace_id == run.workspace_id))
            is None
        )
