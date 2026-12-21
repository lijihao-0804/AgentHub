"""Offline lease races using the real Run transition and event writers."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.graph import execution_lease as lease
from packages.agent_runtime.models import AgentRun, AgentRunEvent

pytestmark = pytest.mark.asyncio


class _Session:
    def __init__(self, status="RUNNING", *, unknown=False):
        pointer = uuid4()
        self.run = AgentRun(
            id=uuid4(),
            workspace_id=uuid4(),
            agent_version_id=uuid4(),
            status=status,
            waiting_approval_id=pointer,
            resume_pending=True,
            subtask_checkpoints={"results": {"child": {"trace": {"unknown": unknown}}}},
        )
        self.action = SimpleNamespace(
            id=pointer,
            decision_status="APPROVED",
            execution_status="NOT_STARTED",
            execution_attempt_count=0,
            safe_result=None,
            failure_code=None,
            claimed_at=None,
            dispatch_started_at=None,
            executed_at=None,
        )
        self.events = []
        self.queries = []

    async def scalar(self, query):
        if query.column_descriptions[0]["entity"] is AgentRunEvent:
            return self.events[-1] if self.events else None
        if query.column_descriptions[0]["name"] == "id":
            assert "FOR UPDATE" in str(query)
            statuses = query.compile().params["execution_status_1"]
            return self.action.id if self.action.execution_status in statuses else None
        self.queries.append(str(query))
        owner = query.compile().params.get("execution_owner_1", self.run.execution_owner)
        if owner != self.run.execution_owner:
            return None
        return self.run

    async def scalars(self, query):
        assert "FOR UPDATE" in str(query)
        return [self.action]

    def add(self, event):
        self.events.append(event)

    async def commit(self):
        pass

    def acquire(self):
        return lease.run_execution_lease(
            lambda: nullcontext(self),
            self.run.workspace_id,
            self.run.id,
            allowed_statuses={"RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"},
        )


@pytest.mark.parametrize("status", ["RUNNING", "WAITING_APPROVAL"])
async def test_expiry_before_release_preserves_checkpoint_recovery_pointer(status):
    db = _Session(status)
    pointer = db.run.waiting_approval_id
    async with db.acquire() as token:
        assert token
        db.run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    if status == "WAITING_APPROVAL":
        assert db.run.status == status and db.run.failure_code is None
        assert db.run.resume_pending
    else:
        assert db.run.status == "NEEDS_ATTENTION"
        assert lease.FENCED_APPROVAL_STATES[db.run.failure_code] == status
        assert not db.run.resume_pending
    assert db.run.waiting_approval_id == pointer
    assert db.run.execution_owner is db.run.completed_at is None
    assert not db.events
    assert all("subtask_checkpoints" in q and "FOR UPDATE" in q for q in db.queries)


@pytest.mark.parametrize("status", ["CANCEL_REQUESTED", "WAITING_APPROVAL", "RUNNING"])
async def test_unknown_child_prevents_cancellation_or_reopening_on_expiry(status):
    db = _Session(status, unknown=True)
    db.run.execution_owner = "expired"
    db.run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    for _ in range(2):
        async with db.acquire() as token:
            assert token is None
    assert db.run.status == "NEEDS_ATTENTION" and db.run.completed_at is not None
    assert db.run.waiting_approval_id is None and not db.run.resume_pending
    assert db.action.execution_status == "NOT_STARTED"
    (event,) = db.events
    assert event.event_type == "run.failed"
    assert event.payload["failure_code"] == db.run.failure_code


async def test_replaced_owner_cannot_be_released_by_old_worker():
    db = _Session()
    async with db.acquire():
        db.run.execution_owner = "replacement"
        expiry = db.run.execution_lease_expires_at
    assert db.run.execution_owner == "replacement"
    assert db.run.execution_lease_expires_at == expiry
    assert db.run.status == "RUNNING" and not db.events


async def test_lease_loss_and_finally_fence_claimed_action_once():
    db = _Session()
    async with db.acquire() as token:
        assert token
        db.action.execution_status = "CLAIMED"
        await lease._release_locked(db, db.run, token, "RUN_EXECUTION_LEASE_LOST")
    assert db.action.execution_status == "UNKNOWN_OUTCOME"
    assert db.run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert db.run.status == "NEEDS_ATTENTION"
    assert len(db.events) == 1


@pytest.mark.parametrize(
    ("status", "owner", "ttl", "renewed"),
    [
        ("RUNNING", "owner", 1, True),
        ("WAITING_APPROVAL", "owner", 1, True),
        ("RUNNING", "replacement", 1, False),
        ("RUNNING", "owner", 0, False),
        ("CANCEL_REQUESTED", "owner", -1, False),
        ("NEEDS_ATTENTION", "owner", 1, False),
    ],
)
async def test_renewal_uses_ownership_after_lock_wait(status, owner, ttl, renewed):
    now = datetime.now(UTC)
    expiry = now + timedelta(seconds=ttl)
    run = _Session(status).run
    run.execution_owner = owner
    run.execution_lease_expires_at = expiry
    assert lease._renew_locked(run, "owner", now) is renewed
    assert run.execution_lease_expires_at == (
        now + timedelta(seconds=lease.LEASE_SECONDS) if renewed else expiry
    )
