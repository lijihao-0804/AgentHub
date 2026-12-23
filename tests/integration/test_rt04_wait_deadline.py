"""Run deadlines while no graph executor is active. Disposable PostgreSQL only."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import with_loader_criteria

from apps.worker.tasks.approvals import _reconcile_approval_runs
from packages.agent_runtime import run_limits
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.approvals import Approval, ApprovalDecisionStatus, reconciliation
from packages.core.config.settings import Settings
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.integration.test_rt06_approval_round import _approve, _load, _restart, _round

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _age(case, seconds=90, *, live=False):
    async with case.factory.begin() as session:
        run = await session.get(AgentRun, case.run_id)
        now = datetime.now(UTC)
        run.started_at = now - timedelta(seconds=seconds)
        run.reconciled_at = now
        if live:
            run.execution_owner = uuid4().hex
            run.execution_lease_expires_at = now + timedelta(hours=1)


async def _failed(case):
    async with case.factory() as session:
        return list(
            await session.scalars(
                select(AgentRunEvent.payload).where(
                    AgentRunEvent.agent_run_id == case.run_id,
                    AgentRunEvent.event_type == "run.failed",
                )
            )
        )


def _beat_factory(first, *others, extra_run_ids=()):
    # Beat scans across workspaces. Scope only its sessions, before ORDER BY/LIMIT,
    # so a synthetic probe or clock cannot reconcile another test's persisted Run.
    ids = {first.run_id, *(case.run_id for case in others), *extra_run_ids}
    scope = with_loader_criteria(AgentRun, AgentRun.id.in_(ids))

    def factory():
        session = first.factory()

        @event.listens_for(session.sync_session, "do_orm_execute")
        def restrict_runs(execution):
            if execution.is_select:
                execution.statement = execution.statement.options(scope)

        return session

    return factory


async def test_beat_expires_wait_before_ttl_without_resume(db_factory, monkeypatch):
    other = await _round(db_factory)
    await _approve(other)
    async with db_factory.begin() as session:
        ready = await session.get(AgentRun, other.run_id)
        ready.started_at = datetime.now(UTC) - timedelta(hours=1)
        ready.reconciled_at = None
        assert ready.resume_pending
    case = await _round(db_factory, wall=60)
    await case.approvals.decide(case.ctx, case.ids[0], decision=ApprovalDecisionStatus.APPROVED)
    await _age(case)
    dispatch = Mock()
    monkeypatch.setattr("apps.worker.tasks.agent_runs.resume_agent_run.delay", dispatch)
    settings = Settings(testing=True, database_url=TEST_DATABASE_URL)
    factory = _beat_factory(case)
    await asyncio.gather(
        *(_reconcile_approval_runs(settings, session_factory=factory) for _ in range(2))
    )
    run, rows, tickets = await _load(case)
    assert run.status == "FAILED" and run.failure_code == "AGENT_WALL_TIMEOUT"
    assert run.completed_at and not run.resume_pending and run.waiting_approval_id is None
    assert [a.decision_status for a in rows] == ["APPROVED", "EXPIRED"]
    assert all(a.execution_status == "NOT_STARTED" for a in rows)
    assert rows[1].decided_at < rows[1].expires_at and not tickets
    assert (await _restart(case)).status == "FAILED"
    dispatch.assert_not_called()
    untouched, _, tickets = await _load(other)
    assert untouched.reconciled_at is None and untouched.resume_pending and not tickets
    assert (await _restart(other)).status == "SUCCEEDED"
    (event,) = await _failed(case)
    assert event["failure_code"] == "AGENT_WALL_TIMEOUT"


def _worker(first, *others, extra_run_ids=()):
    return reconciliation.ApprovalReconciliationService(
        _beat_factory(first, *others, extra_run_ids=extra_run_ids),
        checkpoint_probe=AsyncMock(),
        resume_dispatch=AsyncMock(),
    )


async def test_probe_crossing_deadline_does_not_queue_resume(db_factory, monkeypatch):
    case = await _round(db_factory, wall=600)
    await _approve(case)
    async with db_factory.begin() as session:
        run = await session.get(AgentRun, case.run_id)
        run.started_at = datetime.now(UTC) - timedelta(seconds=550)
        run.reconciled_at = None
    worker = _worker(case)

    async def slow_probe(workspace_id, run_id):
        if run_id == case.run_id:
            clock = Mock()
            clock.now.return_value = run.started_at + timedelta(seconds=600)
            monkeypatch.setattr(run_limits, "datetime", clock)
        return True

    worker.checkpoint_probe.has_checkpoint.side_effect = slow_probe
    await worker.reconcile_candidates(stale_after_seconds=500)
    stored, _, tickets = await _load(case)
    assert stored.failure_code == "AGENT_WALL_TIMEOUT" and not tickets
    assert all(call.args[0].id != case.run_id for call in worker.resume_dispatch.await_args_list)


@pytest.mark.parametrize("status", ["UNKNOWN_OUTCOME", "CLAIMED"])
async def test_wall_expiry_preserves_uncertain_action(db_factory, status):
    case = await _round(db_factory, wall=60)
    await _approve(case)
    await _age(case)
    async with db_factory.begin() as session:
        action = await session.get(Approval, case.ids[0])
        action.execution_status = status
    worker = _worker(case)
    assert await worker.reconcile_candidates() == {"scanned": 1, "changed": 1, "errors": 0}
    run, rows, tickets = await _load(case)
    assert run.status == "NEEDS_ATTENTION" and not run.resume_pending
    assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert [a.execution_status for a in rows] == ["UNKNOWN_OUTCOME", "NOT_STARTED"] and not tickets
    if status == "CLAIMED":
        assert rows[0].failure_code == "ACTION_OUTCOME_UNKNOWN"
    assert await worker.reconcile_candidates() == {"scanned": 0, "changed": 0, "errors": 0}
    assert len(await _failed(case)) == 1
    worker.resume_dispatch.assert_not_awaited()


async def test_wall_batch_excludes_live_unlimited_and_future_waits(db_factory):
    cases = [await _round(db_factory, wall=w) for w in (None, 600, 60, 60, 60)]
    for i, case in enumerate(cases):
        await _age(case, 150 - i * 10, live=i == 2)
    worker = _worker(*cases)
    for index in (3, 4):
        result = await worker.reconcile_candidates(batch_size=1)
        assert result == {"scanned": 1, "changed": 1, "errors": 0}
        assert (await _load(cases[index]))[0].status == "FAILED"
    for case in cases[:3]:
        assert (await _load(case))[0].status == "WAITING_APPROVAL"
    worker.checkpoint_probe.has_checkpoint.assert_not_awaited()
    worker.resume_dispatch.assert_not_awaited()


async def test_wall_event_failure_rolls_back_and_next_beat_retries_only_state(
    db_factory, monkeypatch
):
    case = await _round(db_factory, wall=60)
    await _age(case)
    worker = _worker(case)
    with monkeypatch.context() as patch:
        patch.setattr(reconciliation, "append_run_terminal_event", AsyncMock(side_effect=OSError))
        assert (await worker.reconcile_candidates())["errors"] == 1
    run, rows, _ = await _load(case)
    assert run.status == "WAITING_APPROVAL" and all(a.decision_status == "PENDING" for a in rows)
    assert not await _failed(case)
    await worker.reconcile_candidates()
    assert len(await _failed(case)) == 1
    worker.resume_dispatch.assert_not_awaited()
