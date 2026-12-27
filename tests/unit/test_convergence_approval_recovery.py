"""Synthetic recovery races. Only the sibling predicate runs against in-memory SQLite."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from packages.approvals.contracts import ApprovalExecutionStatus as Status
from packages.approvals.reconciliation import _apply_reconciliation_transition
from packages.approvals.service import _close_reconciled_run
from packages.control_plane.models import OrganizationMembership
from packages.control_plane.rbac import DEVELOPER_PERMISSIONS
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import bind_action_claim
from tests.unit.test_arch_approval_receipts import case as case

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("stage", ["claim", "dispatch"])
@pytest.mark.parametrize(
    "outcome,allowed",
    [
        ("UNKNOWN_OUTCOME", False),
        ("CONFIRMED_SUCCEEDED", False),
        ("CONFIRMED_NOT_EXECUTED", False),
        ("SUCCEEDED", True),
    ],
)
async def test_sibling_cannot_send_after_reconciliation_before_owner_release(
    case, stage, outcome, allowed
):
    run, row = case.run, case.row
    case.ctx.permissions = DEVELOPER_PERMISSIONS
    if stage == "claim":
        row.execution_status = "NOT_STARTED"
        row.claimed_at = None
        row.execution_attempt_count = 0
    with create_engine("sqlite://").connect() as db:
        db.exec_driver_sql(
            "CREATE TABLE approvals (id TEXT, workspace_id TEXT, "
            "run_id TEXT, execution_status TEXT)"
        )
        db.exec_driver_sql(
            "INSERT INTO approvals VALUES (?, ?, ?, ?)",
            [
                (uuid4().hex, run.workspace_id.hex, run.id.hex, outcome),
                (uuid4().hex, run.workspace_id.hex, uuid4().hex, "CONFIRMED_SUCCEEDED"),
                (uuid4().hex, uuid4().hex, run.id.hex, "UNKNOWN_OUTCOME"),
            ],
        )

        def scalar(query):
            entity = query.column_descriptions[0]["expr"]
            if entity is OrganizationMembership.role:
                return "OWNER"
            if entity is type(row):
                return row
            if entity is type(row).id:
                return db.scalar(query)
            return run

        case.session.scalar.side_effect = scalar
        with bind_action_claim(run.id, "worker", row.logical_action_id):
            if stage == "claim":
                claimed = await case.svc.claim_execution(case.ctx, row.id)
                assert (claimed is row) is allowed
                assert row.execution_attempt_count == int(allowed)
            else:
                assert (
                    await case.svc.authorize_dispatch(
                        case.ctx, row, run_id=run.id, owner="worker", consume=True
                    )
                    is allowed
                )
                assert (row.dispatch_started_at is not None) is allowed
        assert case.session.commit.await_count == int(allowed)


async def test_lease_expiring_during_sibling_check_cannot_consume_dispatch(case):
    def locked_reads():
        yield case.run
        yield case.row
        case.run.execution_lease_expires_at = case.now
        yield None

    case.session.scalar.side_effect = locked_reads()
    assert not await case.svc.authorize_dispatch(
        case.ctx, case.row, run_id=case.run.id, owner="worker", consume=True
    )
    assert case.row.dispatch_started_at is None and case.row.execution_status == "CLAIMED"
    case.session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    "reason,output,expected",
    [
        ("ACTION_RECONCILIATION_REQUIRED", None, False),
        ("ACTION_RECONCILIATION_REQUIRED", "", False),
        ("ACTION_RECONCILIATION_REQUIRED", " \t\n", False),
        ("RUN_EXECUTION_LEASE_EXPIRED", "partial", False),
        ("ACTION_RECONCILIATION_REQUIRED", "verified answer", True),
    ],
)
async def test_action_confirmation_alone_is_not_graph_completion(case, reason, output, expected):
    run, row = case.run, case.row
    run.status, run.failure_code, run.final_output = "NEEDS_ATTENTION", reason, output
    run.execution_owner = run.execution_lease_expires_at = None
    row.execution_status = "CONFIRMED_SUCCEEDED"
    row.safe_result = {
        "reconciliation": {
            "conclusion": row.execution_status,
            "logical_action_id": row.logical_action_id,
        }
    }
    case.session.scalars.return_value = [row]
    case.session.scalar.side_effect = [None]  # No unresolved budget attempt.
    assert await _close_reconciled_run(case.session, run, case.now) is expected
    assert run.status == ("SUCCEEDED" if expected else "NEEDS_ATTENTION")
    assert run.completed_at == (case.now if expected else None)
    assert not await _close_reconciled_run(case.session, run, datetime.now(UTC))


@pytest.mark.parametrize("conclusion", [Status.CONFIRMED_SUCCEEDED, Status.CONFIRMED_NOT_EXECUTED])
async def test_lost_lease_then_late_receipt_cannot_overwrite_declaration(case, conclusion):
    run, row = case.run, case.row
    row.dispatch_started_at = case.now
    run.execution_lease_expires_at = case.now - timedelta(seconds=1)
    with bind_action_claim(run.id, "worker", row.logical_action_id):
        with pytest.raises(AgentHubError) as error:
            await case.svc.complete_execution(case.ctx, row.id, status=Status.SUCCEEDED)
        assert error.value.code == "ACTION_OWNER_MISMATCH"
        _apply_reconciliation_transition(run, [], False, approvals=[row])
        assert (run.status, row.execution_status) == ("NEEDS_ATTENTION", "UNKNOWN_OUTCOME")
        assert run.execution_owner is None
        run.final_output = None
        run.model_step_count = run.tool_call_count = 1
        # No unresolved budget attempt or existing terminal event.
        case.session.scalar.side_effect = [run, row, "OWNER", datetime.now(UTC), None, None]
        case.session.scalars.return_value = [row]
        await case.svc.reconcile(
            case.ctx, row.id, conclusion=conclusion, manual=True, note="verified"
        )
        assert run.status == (
            "FAILED" if conclusion == Status.CONFIRMED_NOT_EXECUTED else "NEEDS_ATTENTION"
        )
        evidence = row.safe_result.copy()
        case.session.scalar.side_effect = [run, row]
        await case.svc.complete_execution(
            case.ctx, row.id, status=Status.SUCCEEDED, safe_result={"late": True}
        )
        assert row.execution_status == conclusion and row.safe_result == evidence
        assert row.execution_attempt_count == 1
        case.session.commit.assert_awaited_once()
