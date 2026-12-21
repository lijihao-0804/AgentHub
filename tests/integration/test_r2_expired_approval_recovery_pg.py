"""Isolated PG only. Exercise the Beat and lease-claimant paths on real interrupts."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from packages.agent_runtime.adapters.langgraph import PostgresCheckpointProbe
from packages.agent_runtime.graph.execution_lease import run_execution_lease
from packages.agent_runtime.models import AgentRun
from packages.approvals.models import Approval
from packages.approvals.reconciliation import ApprovalReconciliationService
from tests.integration.test_rt06_approval_round import (
    _approve,
    _load,
    _restart,
    _round,
)
from tests.integration.test_rt06_approval_round import (
    db_factory as db_factory,
)
from tests.integration.test_rt06_approval_round import (
    migrated_database as migrated_database,
)
from tests.integration.test_rt06_approval_round import (
    pytestmark as pytestmark,
)


@pytest.mark.parametrize("gap", [True, False])
@pytest.mark.parametrize("claimant_first", [True, False])
async def test_lost_owner_recovers_exact_batch_once(db_factory, gap, claimant_first):
    case = await _round(db_factory, gap=gap)
    async with db_factory.begin() as session:
        run = await session.get(AgentRun, case.run_id)
        run.execution_owner = "lost"
        run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    if claimant_first:
        async with run_execution_lease(
            db_factory, run.workspace_id, run.id, allowed_statuses={"RUNNING", "WAITING_APPROVAL"}
        ) as token:
            assert token is None
    service = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(case.service.checkpoint_adapter)
    )
    stats = await service.reconcile_candidates(batch_size=100, stale_after_seconds=0)
    assert stats["errors"] == 0
    recovered, rows, tickets = await _load(case)
    assert recovered.status == "WAITING_APPROVAL" and recovered.waiting_approval_id == case.ids[0]
    assert recovered.execution_owner is recovered.execution_lease_expires_at is None
    assert recovered.completed_at is recovered.failure_code is None
    assert not recovered.resume_pending and not tickets
    assert all(row.execution_attempt_count == 0 for row in rows)
    await _approve(case)
    assert (await _restart(case)).status == "SUCCEEDED"
    _, rows, tickets = await _load(case)
    assert len(tickets) == 2 and all(row.execution_attempt_count == 1 for row in rows)


async def test_fence_committed_before_probe_and_racing_unknown_wins(db_factory, monkeypatch):
    from packages.approvals import reconciliation

    case = await _round(db_factory, gap=True)
    async with db_factory.begin() as session:
        run = await session.get(AgentRun, case.run_id)
        run.execution_owner = "lost"
        run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=5)
    read = reconciliation._probe_approval_checkpoint

    async def race(*args):
        head = await read(*args)
        async with db_factory.begin() as session:
            locked = await session.scalar(
                select(AgentRun).where(AgentRun.id == case.run_id).with_for_update(nowait=True)
            )
            assert locked.execution_owner is None and locked.status == "NEEDS_ATTENTION"
            row = await session.get(Approval, case.ids[1], with_for_update={"nowait": True})
            row.decision_status = "APPROVED"
            row.execution_status = "UNKNOWN_OUTCOME"
        return head

    monkeypatch.setattr(reconciliation, "_probe_approval_checkpoint", race)
    service = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(case.service.checkpoint_adapter)
    )
    result = await service.reconcile_run(case.ctx, case.run_id)
    assert result.status == "NEEDS_ATTENTION" and not result.resume_pending
    assert result.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert not (await _load(case))[2]
