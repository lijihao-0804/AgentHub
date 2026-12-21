"""Synthetic locked Runs at the approval/checkpoint commit boundaries."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.approvals.reconciliation import (
    _apply_reconciliation_transition,
    _reconcile_locked,
)


def _case(status="WAITING_APPROVAL", *, unknown=False, execution="NOT_STARTED"):
    action = SimpleNamespace(
        id=uuid4(),
        agent_version_id=uuid4(),
        decision_status="APPROVED",
        execution_status=execution,
        failure_code=None,
        logical_action_id="identity",
    )
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        agent_version_id=action.agent_version_id,
        status=status,
        failure_code=None,
        waiting_approval_id=action.id,
        resume_pending=False,
        completed_at=None,
        started_at=datetime.now(UTC),
        execution_owner=None,
        execution_lease_expires_at=None,
        event_log_complete=True,
        model_step_count=0,
        tool_call_count=0,
        reconciled_at=None,
        subtask_checkpoints={"results": {"child": {"trace": {"unknown": unknown}}}},
    )
    return run, action


@pytest.mark.parametrize("unknown", [True, False])
def test_committed_receipt_recovery_requires_resolved_children(unknown):
    run, action = _case("RUNNING", unknown=unknown, execution="SUCCEEDED")
    for _ in range(2):
        _apply_reconciliation_transition(
            run,
            [],
            True,
            approvals=[action],
            completed=action.id,
            interrupt={},
        )
        assert action.execution_status == "SUCCEEDED"
        if unknown:
            assert (run.status, run.failure_code) == ("NEEDS_ATTENTION", "UNKNOWN_OUTCOME")
            assert not run.resume_pending and run.waiting_approval_id is None
            assert run.completed_at is not None
        else:
            assert run.status == "WAITING_APPROVAL" and run.resume_pending
            assert run.waiting_approval_id == action.id and run.completed_at is None


@pytest.mark.parametrize("execution", ["CLAIMED", "CONFIRMED_NOT_EXECUTED", "CONFIRMED_SUCCEEDED"])
def test_expired_owner_cannot_replace_revocation_with_action_recovery(execution):
    run, action = _case("NEEDS_ATTENTION", execution=execution)
    run.failure_code = "RUN_ACTOR_ACCESS_REVOKED"
    run.execution_owner = "lost"
    run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    _apply_reconciliation_transition(run, [], True, approvals=[action])
    assert run.execution_owner is run.execution_lease_expires_at is None
    assert (run.status, run.failure_code) == ("NEEDS_ATTENTION", "RUN_ACTOR_ACCESS_REVOKED")
    assert not run.resume_pending
    assert action.execution_status == ("UNKNOWN_OUTCOME" if execution == "CLAIMED" else execution)


@pytest.mark.parametrize("owner", [None, "live"])
def test_only_a_live_owner_protects_a_claim(owner):
    run, action = _case("RUNNING", execution="CLAIMED")
    run.execution_owner = owner
    run.execution_lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    _apply_reconciliation_transition(run, [], True, approvals=[action], stale=True)
    if owner:
        assert (run.status, action.execution_status) == ("RUNNING", "CLAIMED")
    else:
        assert (run.status, action.execution_status) == ("NEEDS_ATTENTION", "UNKNOWN_OUTCOME")
        assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED"


@pytest.mark.parametrize("execution", ["CONFIRMED_NOT_EXECUTED", "CONFIRMED_SUCCEEDED"])
def test_manual_conclusion_is_not_a_resumable_checkpoint(execution):
    run, action = _case(execution=execution)
    _apply_reconciliation_transition(run, [], True, approvals=[action])
    assert run.status == "NEEDS_ATTENTION" and not run.resume_pending
    assert action.execution_status == execution


@pytest.mark.asyncio
async def test_wall_expiration_preserves_child_evidence_and_records_actual_terminal_state():
    run, action = _case(unknown=True)
    action.decision_status = "PENDING"
    session = SimpleNamespace(scalar=AsyncMock(return_value=None), add=Mock())
    evidence = run.subtask_checkpoints
    changed, _ = await _reconcile_locked(session, run, False, wall_expired=True, approvals=[action])
    assert changed and action.decision_status == "EXPIRED"
    assert run.subtask_checkpoints is evidence
    assert (run.status, run.failure_code) == ("NEEDS_ATTENTION", "UNKNOWN_OUTCOME")
    assert not run.resume_pending and run.waiting_approval_id is None
    event, step = [call.args[0] for call in session.add.call_args_list]
    assert event.payload["status"] == step.status == run.status
    assert event.payload["failure_code"] == step.safe_metadata["failure_code"] == run.failure_code


@pytest.mark.asyncio
@pytest.mark.parametrize("execution", ["CONFIRMED_NOT_EXECUTED", "CONFIRMED_SUCCEEDED"])
async def test_expired_owner_with_manual_result_does_not_require_saver(execution):
    run, action = _case("RUNNING", execution=execution)
    run.execution_owner = "lost"
    run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    session = SimpleNamespace(scalar=AsyncMock(return_value=None), add=Mock())
    changed, _ = await _reconcile_locked(session, run, False, fence=True, approvals=[action])
    assert changed and run.execution_owner is None
    assert (run.status, run.failure_code) == ("NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED")
    assert run.completed_at is not None and not run.resume_pending
    assert action.execution_status == execution


@pytest.mark.parametrize("status", ["FAILED", "CANCELLED", "SUCCEEDED"])
def test_stale_claim_cannot_be_hidden_by_ordinary_terminal_state(status):
    run, action = _case(status, execution="CLAIMED")
    _apply_reconciliation_transition(run, [], False, approvals=[action], stale=True)
    assert action.execution_status == "UNKNOWN_OUTCOME"
    assert (run.status, run.failure_code) == ("NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED")
