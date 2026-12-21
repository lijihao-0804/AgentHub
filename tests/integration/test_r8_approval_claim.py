import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

from packages.agent_runtime.adapters.langgraph import PostgresCheckpointProbe
from packages.agent_runtime.models import AgentRun
from packages.approvals import Approval, ApprovalExecutionStatus
from packages.approvals.reconciliation import ApprovalReconciliationService
from tests.integration.test_approval_reconcile import _claimed_action
from tests.integration.test_r5_reconcile_replay_pg import _assert_one_failure, _declare
from tests.integration.test_review_dispatch_authority import (
    _approved_write,
)
from tests.integration.test_review_dispatch_authority import (
    db_factory as db_factory,
)
from tests.integration.test_review_dispatch_authority import (
    migrated_database as migrated_database,
)
from tests.integration.test_review_dispatch_authority import (
    pytestmark as pytestmark,
)


async def test_old_resume_cannot_claim_for_replacement_owner(db_factory, monkeypatch):
    ctx, service, _, run_id, approval_id = await _approved_write(db_factory)
    approvals = service.approval_service
    original = approvals.claim_execution
    paused, release = asyncio.Event(), asyncio.Event()
    claims = []

    async def delayed(*args, **kwargs):
        paused.set()
        await release.wait()
        row = await original(*args, **kwargs)
        claims.append(row)
        return row

    monkeypatch.setattr(approvals, "claim_execution", delayed)
    executor = service.action_runtime.registry.resolve("create_ticket")
    dispatch = AsyncMock(wraps=executor.execute)
    monkeypatch.setattr(executor, "execute", dispatch)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        tasks.create_task(service.resume(ctx, run_id=run_id, approval_id=approval_id))
        await paused.wait()
        async with db_factory.begin() as session:
            run = await session.get(AgentRun, run_id, with_for_update=True)
            assert run.status == "RUNNING" and run.execution_owner
            # Inject a takeover while retaining a live lease and the same Run status.
            run.execution_owner = uuid4().hex
        release.set()
    assert claims == [None]
    dispatch.assert_not_called()
    async with db_factory() as session:
        row = await session.get(Approval, approval_id)
        assert row.execution_status == "NOT_STARTED" and row.execution_attempt_count == 0


async def test_manual_conclusion_precedes_owner_expiry_and_checkpoint_probe(db_factory):
    base, ctx, svc, run_id, action = await _claimed_action(db_factory)
    async with db_factory.begin() as session:
        run = await session.get(AgentRun, run_id, with_for_update=True)
        run.status = "RUNNING"
        run.execution_owner = uuid4().hex
        run.execution_lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await svc.complete_execution(
        ctx,
        action.id,
        status=ApprovalExecutionStatus.UNKNOWN_OUTCOME,
        failure_code="ACTION_OUTCOME_UNKNOWN",
    )
    await _declare(svc, ctx, action)
    async with db_factory.begin() as session:
        run = await session.get(AgentRun, run_id, with_for_update=True)
        run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    # A human conclusion is authoritative even when the saver is unavailable.
    adapter = AsyncMock()
    worker = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(adapter)
    )
    recovered = await worker.reconcile_run(ctx, run_id)
    adapter.checkpointer.assert_not_called()
    assert recovered.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    await _declare(svc, ctx, action, "retry")
    await _assert_one_failure(db_factory, base, action, run_id)
