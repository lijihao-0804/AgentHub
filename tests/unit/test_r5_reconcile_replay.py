from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.approvals import service
from packages.approvals.contracts import ApprovalExecutionStatus as Execution
from packages.control_plane.rbac import RECONCILE_ACTION


def _run():
    return SimpleNamespace(
        workspace_id=uuid4(),
        id=uuid4(),
        status="NEEDS_ATTENTION",
        failure_code="RUN_EXECUTION_LEASE_EXPIRED",
        execution_owner=None,
        resume_pending=False,
        final_output="untrusted partial output",
        waiting_approval_id=None,
        completed_at=None,
    )


@pytest.mark.asyncio
async def test_repeated_declaration_rechecks_owner_without_new_audit(monkeypatch):
    run = _run()
    run.execution_owner = "worker"
    action = SimpleNamespace(
        id=uuid4(), execution_status="CONFIRMED_NOT_EXECUTED", decision_status="APPROVED"
    )
    ctx = SimpleNamespace(
        workspace_id=str(run.workspace_id),
        user_id=str(uuid4()),
        request_id="retry",
        permissions={RECONCILE_ACTION},
    )
    now = datetime.now(UTC)
    session = AsyncMock()
    session.__aenter__.return_value = session
    # Only the second declaration can close the Run and check its budget.
    session.scalar.side_effect = [run, action, now, run, action, now, None, run, action]
    session.scalars.return_value = [action]
    monkeypatch.setattr(
        service, "locked_actor_permissions", AsyncMock(return_value=ctx.permissions)
    )
    event = AsyncMock()
    audit = Mock()
    monkeypatch.setattr(service, "append_run_terminal_event", event)
    monkeypatch.setattr(service, "append_audit", audit)
    svc = service.ApprovalService(lambda: session)

    async def replay():
        return await svc.reconcile(
            ctx, action.id, conclusion=Execution.CONFIRMED_NOT_EXECUTED, manual=True, note="repeat"
        )

    assert await replay() is action
    assert run.status == "NEEDS_ATTENTION"
    session.commit.assert_not_awaited()
    run.execution_owner = None
    assert await replay() is action
    assert await replay() is action
    assert run.status == "FAILED" and run.failure_code == "CONFIRMED_NOT_EXECUTED"
    assert run.completed_at == now and run.final_output is None
    event.assert_awaited_once()
    session.commit.assert_awaited_once()
    audit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision,execution",
    [
        ("PENDING", "NOT_STARTED"),
        ("APPROVED", "NOT_STARTED"),
        ("APPROVED", "CLAIMED"),
        ("APPROVED", "UNKNOWN_OUTCOME"),
    ],
)
async def test_replay_cannot_hide_unresolved_sibling(decision, execution):
    run = _run()
    session = AsyncMock()
    session.scalars.return_value = [
        SimpleNamespace(decision_status="APPROVED", execution_status="CONFIRMED_NOT_EXECUTED"),
        SimpleNamespace(decision_status=decision, execution_status=execution),
    ]
    assert not await service._close_reconciled_run(session, run, datetime.now(UTC))
    assert run.status == "NEEDS_ATTENTION" and run.completed_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,resuming,outcome",
    [
        ("RUN_EXECUTION_LEASE_EXPIRED", False, "CONFIRMED_SUCCEEDED"),
        ("RUN_EXECUTION_LEASE_EXPIRED", True, "CONFIRMED_NOT_EXECUTED"),
        ("CHECKPOINT_MISSING", False, "CONFIRMED_NOT_EXECUTED"),
    ],
)
async def test_no_closure_for_unproven_success_or_other_blockers(reason, resuming, outcome):
    run = _run()
    run.failure_code = reason
    run.resume_pending = resuming
    session = AsyncMock()
    session.scalars.return_value = [
        SimpleNamespace(decision_status="APPROVED", execution_status=outcome)
    ]
    assert not await service._close_reconciled_run(session, run, datetime.now(UTC))
    assert run.status == "NEEDS_ATTENTION" and run.failure_code == reason
