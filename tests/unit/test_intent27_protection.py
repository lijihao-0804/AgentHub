"""P0-04: confirming a write does not settle uncertain model usage."""

from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql

from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.agent_runtime.run_budget_ledger import RunBudgetAttempt
from packages.approvals.contracts import ApprovalExecutionStatus as Status
from packages.approvals.models import Approval
from packages.approvals.reconciliation import _reconcile_locked
from packages.approvals.service import _close_reconciled_run
from packages.control_plane.models import OrganizationMembership
from tests.unit.test_arch_approval_receipts import case as case


@pytest.fixture
def budget_db():
    with create_engine("sqlite://").connect() as db:
        db.exec_driver_sql(
            "CREATE TABLE run_budget_attempts "
            "(id TEXT, workspace_id TEXT, run_id TEXT, attempt_kind TEXT, status TEXT)"
        )
        yield db


@pytest.mark.asyncio
async def test_confirmed_write_with_final_output_keeps_unknown_budget_pending(case, budget_db):
    run, row = case.run, case.row
    run.status, run.failure_code = "NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED"
    run.execution_owner = run.execution_lease_expires_at = None
    run.final_output = "Fallback answer"
    row.execution_status = "CONFIRMED_SUCCEEDED"
    row.dispatch_started_at = row.executed_at = case.now
    row.safe_result = {
        "reconciliation": {
            "conclusion": row.execution_status,
            "logical_action_id": row.logical_action_id,
            "evidence_kind": "MANUAL_DECLARATION",
        }
    }
    budget_db.exec_driver_sql(
        "INSERT INTO run_budget_attempts VALUES (?, ?, ?, 'MAIN_MODEL', 'UNKNOWN_OUTCOME')",
        (uuid4().hex, run.workspace_id.hex, run.id.hex),
    )
    case.session.scalar.side_effect = budget_db.scalar
    await _close_reconciled_run(case.session, run, case.now, locked_approvals=[row])

    assert run.status == "NEEDS_ATTENTION"
    assert row.execution_status == "CONFIRMED_SUCCEEDED"
    assert run.final_output == "Fallback answer"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "conclusion,output,kind,expected_failure",
    [
        (Status.CONFIRMED_SUCCEEDED, "answer", "FALLBACK", None),
        (Status.CONFIRMED_SUCCEEDED, None, "RETRY", "ACTION_CONFIRMED_RUN_INCOMPLETE"),
        (Status.CONFIRMED_NOT_EXECUTED, "answer", "SUMMARY", "CONFIRMED_NOT_EXECUTED"),
        (Status.CONFIRMED_NOT_EXECUTED, None, "AUXILIARY", "CONFIRMED_NOT_EXECUTED"),
    ],
)
async def test_replay_closes_once_after_last_matching_bill(
    case, budget_db, conclusion, output, kind, expected_failure
):
    run, row, session = case.run, case.row, case.session
    run.status, run.failure_code = "NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED"
    run.execution_owner = run.execution_lease_expires_at = None
    run.final_output, run.completed_at = output, case.now
    run.model_step_count = run.tool_call_count = 1
    row.execution_status = "UNKNOWN_OUTCOME"
    row.dispatch_started_at = row.executed_at = case.now
    session.scalars.return_value = [row]
    ws, rid = run.workspace_id.hex, run.id.hex
    budget_db.exec_driver_sql(
        "INSERT INTO run_budget_attempts VALUES (?, ?, ?, ?, ?)",
        [
            (uuid4().hex, ws, rid, "MAIN_MODEL", "UNKNOWN_OUTCOME"),
            (uuid4().hex, ws, rid, kind, "UNKNOWN_OUTCOME"),
            (uuid4().hex, ws, rid, "MAIN_MODEL", "RESERVED"),
            (uuid4().hex, ws, uuid4().hex, "MAIN_MODEL", "UNKNOWN_OUTCOME"),
            (uuid4().hex, uuid4().hex, rid, "MAIN_MODEL", "UNKNOWN_OUTCOME"),
        ],
    )

    def lookup(statement):
        entity = statement.column_descriptions[0].get("entity")
        if entity is RunBudgetAttempt:
            sql = str(statement.compile(dialect=postgresql.dialect()))
            assert " FOR " not in sql
            return budget_db.scalar(statement)
        return {
            AgentRun: run,
            Approval: row,
            OrganizationMembership: "OWNER",
            AgentRunEvent: None,
            None: case.now,  # Database clock.
        }[entity]

    session.scalar.side_effect = lookup

    async def declare(note):
        await case.svc.reconcile(case.ctx, row.id, conclusion=conclusion, manual=True, note=note)

    def events():
        return [
            c.args[0] for c in session.add.call_args_list if isinstance(c.args[0], AgentRunEvent)
        ]

    await declare("first")
    receipt = deepcopy(row.safe_result)
    for attempt in ("MAIN_MODEL", kind):
        assert (run.status, run.failure_code) == (
            "NEEDS_ATTENTION",
            "ACTION_RECONCILIATION_REQUIRED",
        )
        assert run.final_output == output and run.completed_at == case.now
        assert not run.resume_pending and not events()
        assert row.execution_status == conclusion and row.execution_attempt_count == 1
        budget_db.exec_driver_sql(
            "UPDATE run_budget_attempts SET status='SETTLED' WHERE workspace_id=? AND run_id=? "
            "AND attempt_kind=? AND status='UNKNOWN_OUTCOME'",
            (ws, rid, attempt),
        )
        await declare("duplicate")

    await declare("again")
    assert run.status == ("FAILED" if expected_failure else "SUCCEEDED")
    assert run.failure_code == expected_failure
    assert run.final_output == (None if expected_failure else output)
    assert row.execution_status == conclusion and row.execution_attempt_count == 1
    assert row.safe_result == receipt
    assert [event.payload["status"] for event in events()] == [run.status]


@pytest.mark.asyncio
async def test_worker_rechecks_mixed_confirmations_without_resuming(case):
    run, session = case.run, case.session
    run.status, run.failure_code = "NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED"
    run.execution_owner = run.execution_lease_expires_at = run.started_at = None
    run.completed_at = case.now
    run.model_step_count, run.tool_call_count = 1, 2
    outcomes = [Status.CONFIRMED_SUCCEEDED, Status.CONFIRMED_NOT_EXECUTED]
    rows = [Approval(decision_status="APPROVED", execution_status=outcome) for outcome in outcomes]
    # First pass sees the missing bill. Second pass sees settlement, then reads
    # the latest event and step sequences before appending the terminal records.
    session.scalar.side_effect = [uuid4(), None, None, None]
    changed, _ = await _reconcile_locked(session, run, False, approvals=rows)
    assert not changed and run.status == "NEEDS_ATTENTION" and run.final_output == "done"
    session.add.assert_not_called()
    changed, _ = await _reconcile_locked(session, run, False, approvals=rows)
    assert changed and (run.status, run.failure_code) == ("FAILED", "CONFIRMED_NOT_EXECUTED")
    assert not run.resume_pending and run.final_output is None
    assert [row.execution_status for row in rows] == outcomes
    event, step = [call.args[0] for call in session.add.call_args_list]
    assert event.payload["status"] == step.status == "FAILED"
