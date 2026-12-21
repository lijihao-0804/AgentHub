"""Offline policy interrupts with the production probe and lease reconciliation."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.adapters.langgraph import PostgresCheckpointProbe, checkpoint_config
from packages.agent_runtime.graph.execution_lease import FENCED_APPROVAL_STATES
from packages.agent_runtime.models import AgentRun
from packages.approvals import completed_checkpoint, reconciliation
from tests.unit.test_rt06_approval_graph import Round

pytestmark = pytest.mark.asyncio


async def scenario(monkeypatch, status="RUNNING"):
    case = Round()
    original = case.app.ainvoke

    async def start(state, config):
        return await original(
            {
                **state,
                "run_id": str(case.run.id),
                "agent_version_id": str(case.run.agent_version_id),
            },
            config,
        )

    app = case.app
    case.app = SimpleNamespace(ainvoke=start)
    await case.start()
    case.app = app
    run = case.run
    rows = list(case.rows.values())
    run.created_by = uuid4()
    run.resolved_spec_hash = "v1"
    run.status = status
    run.failure_code = run.completed_at = run.reconciled_at = None
    run.started_at = datetime.now(UTC) - timedelta(minutes=1)
    run.execution_owner = "dead"
    run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    run.waiting_approval_id = rows[0].id if status == "WAITING_APPROVAL" else None
    run.resume_pending = False
    for row in rows:
        row.requested_by = run.created_by
        row.idempotency_key = row.logical_action_id
        row.execution_attempt_count = 0

    db = SimpleNamespace(open=False, commits=0)

    async def scalar(query):
        if query.column_descriptions[0]["expr"] is AgentRun:
            return run
        return "v1"

    async def commit():
        db.commits += 1

    @asynccontextmanager
    async def sessions():
        db.open = True
        try:
            yield SimpleNamespace(
                scalar=scalar,
                scalars=AsyncMock(return_value=rows),
                commit=commit,
                refresh=AsyncMock(),
            )
        finally:
            db.open = False

    @asynccontextmanager
    async def saver():
        assert not db.open and db.commits >= 1
        assert run.execution_owner is None and run.execution_lease_expires_at is None
        assert run.status == "NEEDS_ATTENTION" and run.failure_code in FENCED_APPROVAL_STATES
        yield case.saver

    for name in (
        "_append_reconciliation_step",
        "append_run_terminal_event",
        "append_approval_wait_event",
    ):
        monkeypatch.setattr(reconciliation, name, AsyncMock())
    monkeypatch.setattr(reconciliation, "wall_budget", AsyncMock(return_value=None))
    probe = PostgresCheckpointProbe(
        SimpleNamespace(checkpointer=saver, config_for_run=checkpoint_config)
    )
    worker = reconciliation.ApprovalReconciliationService(sessions, checkpoint_probe=probe)
    return case, worker, rows, db


@pytest.mark.parametrize("status", ["RUNNING", "WAITING_APPROVAL"])
@pytest.mark.parametrize("decision", ["PENDING", "APPROVED"])
async def test_fence_then_recover_original_interrupt(monkeypatch, status, decision):
    case, worker, rows, db = await scenario(monkeypatch, status)
    rows[0].decision_status = decision
    run, changed, _ = await worker._recover(case.run.workspace_id, case.run.id)
    assert changed and db.commits == 2
    assert run.status == "WAITING_APPROVAL" and run.waiting_approval_id == rows[0].id
    assert run.resume_pending == (decision == "APPROVED")
    assert run.completed_at is run.failure_code is None
    reconciliation.append_run_terminal_event.assert_not_awaited()
    case.service.approval_service.claim_execution.assert_not_awaited()


@pytest.mark.parametrize(
    "fault",
    ["pointer", "args", "version", "logical", "duplicate", "foreign_error", "unknown", "claimed"]
)
async def test_conflicts_never_resume(monkeypatch, fault):
    case, worker, rows, _ = await scenario(monkeypatch, "WAITING_APPROVAL")
    if fault == "pointer":
        case.run.waiting_approval_id = rows[1].id
    elif fault == "args":
        rows[1].canonical_arguments = {}
    elif fault == "version":
        rows[0].agent_version_id = uuid4()
    elif fault == "logical":
        rows[1].logical_action_id = str(uuid4())
    elif fault == "foreign_error":
        head = await case.saver.aget_tuple(case.config)
        head.pending_writes.append(("other-task", "__error__", RuntimeError()))
        case.saver.aget_tuple = AsyncMock(return_value=head)
    elif fault == "duplicate":
        head = await case.saver.aget_tuple(case.config)
        head.pending_writes.extend(list(head.pending_writes))
        case.saver.aget_tuple = AsyncMock(return_value=head)
    else:
        rows[1].execution_status = "CLAIMED" if fault == "claimed" else "UNKNOWN_OUTCOME"
    hook = AsyncMock(return_value=rows[0].id)
    monkeypatch.setattr(completed_checkpoint, "completed_anchor", hook)
    run, _, _ = await worker._recover(case.run.workspace_id, case.run.id)
    assert run.status == "NEEDS_ATTENTION" and not run.resume_pending
    assert run.execution_owner is None
    if fault in ("claimed", "unknown"):
        assert rows[1].execution_status == "UNKNOWN_OUTCOME"
        assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    else:
        assert run.failure_code == "APPROVAL_CHECKPOINT_INVALID"
    hook.assert_not_awaited()


@pytest.mark.parametrize("race", ["none", "owner", "receipt", "unknown", "missing"])
async def test_completed_anchor_is_unlocked_and_rechecked(monkeypatch, race):
    case, worker, rows, db = await scenario(monkeypatch)
    anchor = rows[0]
    case.run.waiting_approval_id = anchor.id
    anchor.decision_status = "APPROVED"
    anchor.execution_status = "SUCCEEDED"
    anchor.safe_result = {"id": "original"}
    for other in rows[1:]:
        other.decision_status = "DENIED"
    head = await case.saver.aget_tuple(case.config)
    head.pending_writes.clear()
    case.saver.aget_tuple = AsyncMock(return_value=head)

    async def verify(probe, run, approvals):
        assert not db.open and probe is worker.checkpoint_probe
        assert approvals[0].id == anchor.id
        if race == "owner":
            case.run.execution_owner = "other"
        if race == "receipt":
            anchor.safe_result = {"id": "changed"}
        if race == "unknown":
            rows[1].execution_status = "UNKNOWN_OUTCOME"
        return None if race == "missing" else anchor.id

    hook = AsyncMock(side_effect=verify)
    monkeypatch.setattr(completed_checkpoint, "completed_anchor", hook)
    run, _, _ = await worker._recover(case.run.workspace_id, case.run.id)
    hook.assert_awaited_once()
    if race == "none":
        assert run.status == "WAITING_APPROVAL" and run.resume_pending
        assert run.waiting_approval_id == anchor.id
    else:
        assert run.status == "NEEDS_ATTENTION" and not run.resume_pending
        if race == "owner":
            assert run.execution_owner == "other"
        if race == "unknown":
            assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED"


async def test_new_interrupt_replaces_previous_running_pointer(monkeypatch):
    case, worker, rows, _ = await scenario(monkeypatch)
    rows[0].decision_status = "DENIED"
    case.run.waiting_approval_id = rows[0].id
    await case.resume()
    run, _, _ = await worker._recover(case.run.workspace_id, case.run.id)
    assert run.status == "WAITING_APPROVAL" and run.waiting_approval_id == rows[1].id
    assert not run.resume_pending
