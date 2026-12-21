"""Worker terminal decisions on a locked Run, without a database or broker."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.worker.tasks import agent_runs as worker
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.approvals.models import Approval


def _case(monkeypatch, status, *, unknown=True, claimed=False):
    approval_id = uuid4()
    run = AgentRun(
        id=uuid4(),
        workspace_id=uuid4(),
        created_by=uuid4(),
        agent_version_id=uuid4(),
        status=status,
        waiting_approval_id=approval_id,
        resume_pending=True,
        event_log_complete=True,
        subtask_checkpoints={"results": {"child": {"trace": {"unknown": unknown}}}},
    )
    queries = []
    events = []

    async def scalar(statement):
        entity = statement.column_descriptions[0]["entity"]
        queries.append((entity, str(statement)))
        if entity is AgentRun:
            return run
        if entity is Approval:
            return approval_id if claimed else None
        assert entity is AgentRunEvent
        return events[-1] if events else None

    session = SimpleNamespace(scalar=scalar, add=events.append, commit=AsyncMock())
    revoked = AsyncMock(return_value=None)
    monkeypatch.setattr(worker, "_authorized_run_context", revoked)
    monkeypatch.setattr(worker, "_build_service", Mock(side_effect=AssertionError("dispatch")))

    def factory():
        return nullcontext(session)

    async def deliver():
        if status == "WAITING_APPROVAL":
            await worker._resume_agent_run(None, run.id, approval_id, session_factory=factory)
        else:
            await worker._execute_agent_run(
                None,
                workspace_id=run.workspace_id,
                run_id=run.id,
                request_id="worker",
                session_factory=factory,
            )

    return run, deliver, queries, events, session.commit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,unknown,claimed,expected,code",
    [
        ("CANCEL_REQUESTED", False, False, "CANCELLED", None),
        ("CANCEL_REQUESTED", True, False, "NEEDS_ATTENTION", "UNKNOWN_OUTCOME"),
        ("CANCEL_REQUESTED", False, True, "NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED"),
        ("CANCEL_REQUESTED", True, True, "NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED"),
        ("RUNNING", True, False, "NEEDS_ATTENTION", "RUN_ACTOR_ACCESS_REVOKED"),
        ("WAITING_APPROVAL", True, False, "NEEDS_ATTENTION", "RUN_ACTOR_ACCESS_REVOKED"),
    ],
)
async def test_duplicate_delivery_closes_once(
    monkeypatch, source, unknown, claimed, expected, code
):
    run, deliver, queries, events, commit = _case(
        monkeypatch, source, unknown=unknown, claimed=claimed
    )
    await deliver()
    assert (run.status, run.failure_code) == (expected, code)
    assert run.waiting_approval_id is None and run.resume_pending is False
    assert run.completed_at is not None and run.event_log_complete is False
    completed = run.completed_at
    await deliver()
    assert run.completed_at == completed
    commit.assert_awaited_once_with()
    assert len(events) == 1
    assert events[0].agent_run_id == run.id
    assert events[0].payload["status"] == expected
    assert events[0].payload.get("failure_code") == code
    assert queries[0][0] is AgentRun
    assert "FOR UPDATE" in queries[0][1] and "subtask_checkpoints" in queries[0][1]
    if source == "CANCEL_REQUESTED":
        assert queries[1][0] is Approval


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["CANCEL_REQUESTED", "RUNNING", "WAITING_APPROVAL"])
@pytest.mark.parametrize("ttl", [-60, 60])
async def test_unowned_delivery_cannot_close_another_execution(monkeypatch, source, ttl):
    run, deliver, queries, events, commit = _case(monkeypatch, source, claimed=True)
    run.execution_owner = "other"
    run.execution_lease_expires_at = datetime.now(UTC) + timedelta(seconds=ttl)
    before = vars(run).copy()
    await deliver()
    assert vars(run) == before
    assert [entity for entity, _ in queries] == [AgentRun]
    assert not events
    commit.assert_not_awaited()
