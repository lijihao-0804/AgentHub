from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.approval_wait import cancel_locked_wait
from packages.approvals.models import Approval
from tests.unit.test_arch_lease_transitions import _Session

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("status", ["RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"])
@pytest.mark.parametrize("outcome", ["CLAIMED", "UNKNOWN_OUTCOME"])
async def test_ownerless_action_blocks_redelivery(status, outcome):
    db = _Session(status)
    db.action.id = uuid4()  # A sibling of the current wait.
    db.action.execution_status = outcome
    db.action.execution_attempt_count = 1
    db.action.claimed_at = datetime.now(UTC)
    for _ in range(2):
        async with db.acquire() as owner:
            assert owner is None
    assert db.action.execution_status == "UNKNOWN_OUTCOME"
    assert db.action.execution_attempt_count == 1
    assert db.run.status == "NEEDS_ATTENTION"
    assert db.run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert db.run.execution_owner is db.run.execution_lease_expires_at is None
    assert not db.run.resume_pending and db.run.waiting_approval_id is None
    assert [event.event_type for event in db.events] == ["run.failed"]


async def test_committed_receipt_allows_checkpoint_replay():
    db = _Session("WAITING_APPROVAL")
    db.action.execution_status = "SUCCEEDED"
    db.action.execution_attempt_count = 1
    db.action.claimed_at = db.action.executed_at = datetime.now(UTC)
    db.action.safe_result = {"ticket": "fake"}
    async with db.acquire() as owner:
        assert owner
    assert db.action.safe_result == {"ticket": "fake"}
    assert db.action.execution_status == "SUCCEEDED" and not db.events


@pytest.mark.parametrize(
    "field",
    [
        "execution_attempt_count",
        "claimed_at",
        "dispatch_started_at",
        "executed_at",
        "safe_result",
        "failure_code",
        None,
    ],
)
async def test_wait_cancel_preserves_historical_claim(field):
    db = _Session("WAITING_APPROVAL")
    db.flush = AsyncMock()
    run = db.run
    db.action = Approval(
        id=run.waiting_approval_id,
        workspace_id=run.workspace_id,
        run_id=run.id,
        requested_by=run.created_by,
        agent_version_id=run.agent_version_id,
        decision_status="PENDING",
        execution_status="NOT_STARTED",
        execution_attempt_count=0,
    )
    if field:
        value = {"execution_attempt_count": 1, "safe_result": {}, "failure_code": "OLD"}.get(
            field, datetime.now(UTC)
        )
        setattr(db.action, field, value)
    assert await cancel_locked_wait(
        db, workspace_id=run.workspace_id, agent_run=run, request_id="cancel"
    )
    if field:
        assert run.status == "NEEDS_ATTENTION"
        assert db.action.decision_status == "PENDING" and db.action.decided_at is None
        assert getattr(db.action, field) == value
    else:
        assert run.status == db.action.decision_status == "CANCELLED"
    assert len(db.events) == 1 and not run.resume_pending
