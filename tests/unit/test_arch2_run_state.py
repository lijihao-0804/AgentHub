"""Run lease and interactive terminal combinations, without database or broker."""

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.interactive_transitions import InteractiveRunTransitions
from packages.agent_runtime.runtime_service import AgentRunService
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_arch_lease_transitions import _Session

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("status", ["RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"])
@pytest.mark.parametrize("claimed", [False, True])
async def test_ownerless_redelivery_fences_unknown_child_before_graph(status, claimed):
    db = _Session(status)
    db.run.subtask_checkpoints["results"]["child"]["receipts"] = [
        {"attempt_status": "FAILED", "dispatch_uncertain": True}
    ]
    if claimed:
        db.action.execution_status = "CLAIMED"
    for _ in range(2):
        async with db.acquire() as token:
            assert token is None
    assert db.run.execution_owner is db.run.waiting_approval_id is None
    assert not db.run.resume_pending and db.run.completed_at is not None
    assert db.run.status == "NEEDS_ATTENTION"
    assert db.run.subtask_checkpoints["results"]["child"]["receipts"]
    assert db.action.execution_status == ("UNKNOWN_OUTCOME" if claimed else "NOT_STARTED")
    (event,) = db.events
    assert event.event_type == "run.failed"
    assert event.payload["failure_code"] == db.run.failure_code == (
        "ACTION_RECONCILIATION_REQUIRED" if claimed else "UNKNOWN_OUTCOME"
    )


@pytest.mark.parametrize("expired", [False, True])
async def test_interactive_terminal_retires_wait_and_resume_outbox(expired):
    db = _Session("WAITING_APPROVAL")
    session = AsyncMock(spec=AsyncSession)
    now = datetime.now(UTC)
    transitions = InteractiveRunTransitions()
    if expired:
        db.run.execution_owner = "expired"
        db.run.execution_lease_expires_at = now
        updated = _Session("NEEDS_ATTENTION").run
        updated.id = db.run.id
        updated.workspace_id = db.run.workspace_id
        updated.agent_version_id = db.run.agent_version_id
        session.scalar.side_effect = [updated, None]
        await transitions.fence_expired(
            session, workspace_id=db.run.workspace_id, run=db.run, now=now
        )
        statement = session.scalar.await_args_list[0].args[0]
        session.add.assert_called_once()
        assert session.add.call_args.args[0].event_type == "run.failed"
    else:
        session.scalars.return_value = []
        await transitions.cancel_drafts(
            session, workspace_id=db.run.workspace_id, run_ids=[db.run.id], now=now
        )
        statement = session.scalars.await_args.args[0]
    query = statement.compile(dialect=postgresql.dialect())
    if not expired:
        assert "agent_runs.subtask_checkpoints IS NULL" in str(query)
    assert query.params["waiting_approval_id"] is None
    assert query.params["resume_pending"] is False
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("problem", ["revoked", "missing_checkpoint"])
async def test_wrong_approval_cannot_fail_the_active_wait(problem):
    db = _Session("WAITING_APPROVAL")
    pointer = db.run.waiting_approval_id
    context = SimpleNamespace(
        workspace_id=str(db.run.workspace_id), permissions={"agent_run"}, request_id="resume"
    )
    service = AgentRunService(
        lambda: nullcontext(db),
        approval_service=object(),
        checkpoint_adapter=None if problem == "missing_checkpoint" else object(),
        summary_request_counter=None,
    )
    service._authoritative_run_context = AsyncMock(return_value=context)
    if problem == "revoked":
        service._authoritative_run_context.side_effect = AgentHubError("FORBIDDEN", "revoked", 403)
    service._fail_resume_safely = AsyncMock()
    service._load_run = AsyncMock(return_value=db.run)
    with pytest.raises(AgentHubError) as exc:
        await service.resume(context, run_id=db.run.id, approval_id=uuid4())
    assert (exc.value.code, exc.value.status_code) == ("APPROVAL_RESUME_MISMATCH", 409)
    service._authoritative_run_context.assert_not_awaited()
    service._fail_resume_safely.assert_not_awaited()
    assert db.run.status == "WAITING_APPROVAL" and db.run.waiting_approval_id == pointer
    assert db.run.resume_pending and db.run.execution_owner is None
    assert db.run.completed_at is db.run.failure_code is None
    assert not db.events
