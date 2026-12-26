"""Offline crash windows between an action commit and the Run terminal commit."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from packages.agent_runtime.graph.execution_lease import _release_locked
from packages.agent_runtime.models import AgentRunEvent
from packages.approvals.contracts import ApprovalExecutionStatus as Status
from packages.approvals.reconciliation import _reconcile_locked
from packages.control_plane.rbac import DEVELOPER_PERMISSIONS, ORGANIZATION_ADMIN_PERMISSIONS
from packages.core.execution_context.dispatch import bind_action_claim
from tests.unit.test_arch_approval_receipts import case as case

pytestmark = pytest.mark.asyncio


async def _recover_after_crash(case, path, *siblings):
    run = case.run
    run.started_at = case.now
    run.model_step_count = run.tool_call_count = 1
    run.final_output = None
    run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    case.session.scalar.side_effect = None
    case.session.scalar.return_value = None
    case.session.scalars.return_value = [case.row, *siblings]
    if path == "unowned":
        run.execution_owner = run.execution_lease_expires_at = None
    if path == "lease":
        await _release_locked(case.session, run, "worker", "RUN_EXECUTION_INTERRUPTED")
    else:
        await _reconcile_locked(case.session, run, False, fence=True)
    assert run.execution_owner is run.execution_lease_expires_at is None


@pytest.mark.parametrize("path", ["lease", "beat"])
@pytest.mark.parametrize("consumed", [False, True])
async def test_cancel_between_claim_and_run_commit(case, path, consumed):
    run, row = case.run, case.row
    run.waiting_approval_id = row.id
    if not consumed:
        run.status = "CANCEL_REQUESTED"
    case.ctx.permissions = DEVELOPER_PERMISSIONS
    # A cancellation stops at the locked claim. Otherwise the sibling probe
    # precedes the locked organization and workspace role reads.
    case.session.scalar.side_effect = (
        [run, row, None, "MEMBER", "DEVELOPER"] if consumed else [run, row]
    )
    allowed = await case.svc.authorize_dispatch(
        case.ctx, row, run_id=run.id, owner="worker", consume=True
    )
    assert allowed is consumed
    assert case.session.scalar.await_count == (5 if consumed else 2)
    case.session.commit.assert_awaited_once()
    if consumed:
        assert row.dispatch_started_at is not None
        run.status = "CANCEL_REQUESTED"
    else:
        assert row.dispatch_started_at is None and row.executed_at is not None
        assert (row.execution_status, row.failure_code) == ("FAILED", "ACTION_NOT_DISPATCHED")
    await _recover_after_crash(case, path)
    if consumed:
        assert row.execution_status == "UNKNOWN_OUTCOME"
        assert (run.status, run.failure_code) == (
            "NEEDS_ATTENTION",
            "ACTION_RECONCILIATION_REQUIRED",
        )
    else:
        assert (run.status, run.failure_code) == ("CANCELLED", None)


@pytest.mark.parametrize("path", ["lease", "beat"])
@pytest.mark.parametrize("role", ["VIEWER", None])
async def test_revoked_before_dispatch_preserves_non_dispatch_receipt(case, path, role):
    run, row = case.run, case.row
    run.waiting_approval_id = row.id
    case.ctx.permissions = DEVELOPER_PERMISSIONS
    case.session.scalar.side_effect = [run, row, None, "MEMBER", role]
    assert not await case.svc.authorize_dispatch(
        case.ctx, row, run_id=run.id, owner="worker", consume=True
    )
    case.session.commit.assert_awaited_once()
    assert row.dispatch_started_at is None and row.executed_at is not None
    assert (row.execution_status, row.failure_code) == ("FAILED", "ACTION_NOT_DISPATCHED")
    run.status = "CANCEL_REQUESTED"
    await _recover_after_crash(case, path)
    assert (run.status, run.failure_code) == ("CANCELLED", None)
    assert (row.execution_status, row.failure_code) == ("FAILED", "ACTION_NOT_DISPATCHED")


@pytest.mark.parametrize("path", ["lease", "beat"])
@pytest.mark.parametrize("conclusion", [Status.CONFIRMED_NOT_EXECUTED, Status.CONFIRMED_SUCCEEDED])
async def test_manual_receipt_before_owner_loss_needs_no_checkpoint_probe(case, path, conclusion):
    run, row = case.run, case.row
    run.waiting_approval_id = row.id
    run.final_output = None
    case.ctx.permissions = ORGANIZATION_ADMIN_PERMISSIONS
    case.session.scalar.side_effect = [run, row, None, "OWNER"]
    assert await case.svc.authorize_dispatch(
        case.ctx, row, run_id=run.id, owner="worker", consume=True
    )
    assert case.session.scalar.await_count == 4 and row.dispatch_started_at is not None
    case.session.scalar.side_effect = [run, row]
    with bind_action_claim(run.id, "worker", row.logical_action_id):
        await case.svc.complete_execution(case.ctx, row.id, status=Status.UNKNOWN_OUTCOME)
    case.session.scalar.side_effect = [run, row, "OWNER", datetime.now(UTC)]
    await case.svc.reconcile(case.ctx, row.id, conclusion=conclusion, manual=True, note="checked")
    assert case.session.commit.await_count == 3
    assert run.status == "RUNNING" and run.execution_owner == "worker"
    await _recover_after_crash(case, path)
    assert row.execution_status == conclusion
    events = [
        call.args[0]
        for call in case.session.add.call_args_list
        if isinstance(call.args[0], AgentRunEvent)
    ]
    assert (run.completed_at is not None, len(events)) == (True, 1), run.failure_code
    assert (run.status, run.failure_code) == ("NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED")
    assert events[0].payload["failure_code"] == run.failure_code and not run.resume_pending


@pytest.mark.parametrize("path", ["lease", "beat", "unowned"])
@pytest.mark.parametrize(
    "damage",
    [
        "decision_status",
        "execution_status",
        "execution_attempt_count",
        "claimed_at",
        "executed_at",
        "reversed_time",
        "late_decision",
        "naive_time",
        "dispatch_started_at",
        "failure_code",
        "safe_result",
        "logical_action_id",
        "idempotency_key",
        "canonical_arguments",
        "run_id",
        "workspace_id",
        "agent_version_id",
        "requested_by",
        "waiting_approval_id",
    ],
)
async def test_damaged_non_dispatch_receipt_cannot_prove_cancellation(case, path, damage):
    run, row = case.run, case.row
    run.waiting_approval_id = row.id
    run.status = "CANCEL_REQUESTED"
    assert not await case.svc.authorize_dispatch(
        case.ctx, row, run_id=run.id, owner="worker", consume=True
    )
    assert row.failure_code == "ACTION_NOT_DISPATCHED"
    if damage == "waiting_approval_id":
        run.waiting_approval_id = uuid4()
    elif damage == "reversed_time":
        row.executed_at = row.claimed_at - timedelta(seconds=1)
    elif damage == "late_decision":
        row.decided_at = row.claimed_at + timedelta(seconds=1)
    elif damage == "naive_time":
        row.claimed_at = row.claimed_at.replace(tzinfo=None)
    else:
        replacements = {
            "decision_status": "DENIED",
            "execution_status": "NOT_STARTED",
            "execution_attempt_count": 2,
            "claimed_at": None,
            "executed_at": None,
            "dispatch_started_at": row.claimed_at,
            "failure_code": "OTHER",
            "safe_result": {"receipt": "conflict"},
            "logical_action_id": "other",
            "idempotency_key": "other",
            "canonical_arguments": {"changed": True},
        }
        setattr(row, damage, replacements.get(damage, uuid4()))
    await _recover_after_crash(case, path)
    assert run.status == "NEEDS_ATTENTION" and not run.resume_pending


@pytest.mark.parametrize("path", ["lease", "beat"])
async def test_non_dispatch_does_not_clear_an_uncertain_sibling(case, path):
    run, row = case.run, case.row
    run.waiting_approval_id = row.id
    run.status = "CANCEL_REQUESTED"
    assert not await case.svc.authorize_dispatch(
        case.ctx, row, run_id=run.id, owner="worker", consume=True
    )
    sibling = type(row)(
        id=uuid4(),
        workspace_id=run.workspace_id,
        run_id=run.id,
        agent_version_id=run.agent_version_id,
        requested_by=run.created_by,
        decision_status="APPROVED",
        execution_status="CLAIMED",
        execution_attempt_count=1,
        claimed_at=case.now,
        dispatch_started_at=case.now,
    )
    await _recover_after_crash(case, path, sibling)
    assert sibling.execution_status == "UNKNOWN_OUTCOME"
    assert (run.status, run.failure_code) == ("NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED")


@pytest.mark.parametrize("path", ["lease", "beat", "unowned"])
@pytest.mark.parametrize("damage", [None, "attempt", "dispatch", "missing_pointer"])
async def test_unclaimed_wait_requires_consistent_evidence(case, path, damage):
    run, row = case.run, case.row
    run.status = "CANCEL_REQUESTED"
    run.waiting_approval_id = None if damage == "missing_pointer" else row.id
    row.execution_status = "NOT_STARTED"
    row.execution_attempt_count = 1 if damage == "attempt" else 0
    row.claimed_at = None
    row.dispatch_started_at = case.now if damage == "dispatch" else None
    await _recover_after_crash(case, path)
    assert run.status == ("CANCELLED" if damage is None else "NEEDS_ATTENTION")
