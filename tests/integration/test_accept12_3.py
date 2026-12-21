from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import undefer

from packages.agent_runtime.approval_wait import cancel_locked_wait
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.approvals import Approval, ApprovalExecutionStatus
from tests.integration.test_approval_resume_and_binding_safety import (
    _seed_approval,
    _waiting_approval,
)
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


@pytest.mark.parametrize("report_unknown", [False, True])
async def test_direct_claim_prevents_graph_reentry(db_factory, monkeypatch, report_unknown):
    ctx, runtime, _, run_id, action_id = await _approved_write(db_factory)
    async with db_factory.begin() as session:
        run = await session.get(AgentRun, run_id, with_for_update=True)
        assert run.execution_owner is None
        run.status = "RUNNING"
        run.waiting_approval_id = None
        run.resume_pending = False
    approvals = runtime.approval_service
    assert await approvals.claim_execution(ctx, action_id) is not None
    if report_unknown:
        await approvals.complete_execution(
            ctx,
            action_id,
            status=ApprovalExecutionStatus.UNKNOWN_OUTCOME,
            failure_code="ACTION_OUTCOME_UNKNOWN",
        )
    graph = AsyncMock(side_effect=AssertionError("unexpected graph dispatch"))
    monkeypatch.setattr(runtime, "_invoke_graph", graph)
    for _ in range(2):
        result = await runtime.execute_prepared_run(ctx, run_id=run_id)
        assert result.status == "NEEDS_ATTENTION"
        assert result.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    graph.assert_not_called()
    async with db_factory() as session:
        run = await session.get(AgentRun, run_id)
        row = await session.get(Approval, action_id)
        assert row.execution_status == "UNKNOWN_OUTCOME" and row.execution_attempt_count == 1
        assert run.execution_owner is run.execution_lease_expires_at is None
        events = await session.scalars(
            select(AgentRunEvent).where(
                AgentRunEvent.agent_run_id == run_id, AgentRunEvent.event_type == "run.failed"
            )
        )
        assert events.one().payload["failure_code"] == run.failure_code


async def test_pending_wait_with_claim_history_is_preserved(db_factory):
    base, gateway = await _seed_approval(db_factory)
    _, _, waiting, action = await _waiting_approval(db_factory, base, gateway)
    claimed_at = datetime.now(UTC)
    async with db_factory.begin() as session:
        row = await session.get(Approval, action.id)
        row.claimed_at = claimed_at
    async with db_factory.begin() as session:
        run = await session.get(
            AgentRun,
            waiting.run_id,
            options=[undefer(AgentRun.subtask_checkpoints)],
            with_for_update=True,
        )
        assert await cancel_locked_wait(
            session, workspace_id=run.workspace_id, agent_run=run, request_id="cancel"
        )
    async with db_factory() as session:
        run = await session.get(AgentRun, waiting.run_id)
        row = await session.get(Approval, action.id)
        assert run.status == "NEEDS_ATTENTION" and not run.resume_pending
        assert row.decision_status == "PENDING" and row.decided_at is None
        assert row.claimed_at == claimed_at and row.execution_status == "NOT_STARTED"
