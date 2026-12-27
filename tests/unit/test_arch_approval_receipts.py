"""Locked action and receipt transition examples. No database or external calls."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.approvals.contracts import ApprovalExecutionStatus as Status
from packages.approvals.models import Approval
from packages.approvals.service import ApprovalService, _close_reconciled_run
from packages.control_plane.rbac import RECONCILE_ACTION
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import bind_action_claim

pytestmark = pytest.mark.asyncio


@pytest.fixture
def case():
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        agent_version_id=uuid4(),
        created_by=uuid4(),
        execution_owner="worker",
        execution_lease_expires_at=now + timedelta(minutes=1),
        status="RUNNING",
        subtask_checkpoints={},
        failure_code=None,
        completed_at=None,
        waiting_approval_id=None,
        resume_pending=False,
        final_output="done",
    )
    ctx = SimpleNamespace(
        workspace_id=str(run.workspace_id),
        user_id=str(run.created_by),
        permissions={RECONCILE_ACTION},
        organization=SimpleNamespace(organization_id=str(uuid4())),
        request_id="synthetic",
    )
    row = Approval(
        id=uuid4(),
        run_id=run.id,
        workspace_id=run.workspace_id,
        agent_version_id=run.agent_version_id,
        requested_by=run.created_by,
        decision_status="APPROVED",
        execution_status="CLAIMED",
        claimed_at=now,
        execution_attempt_count=1,
        tool_revision_id=uuid4(),
        tool_identity="create_ticket",
        logical_action_id="logical",
        idempotency_key="logical",
        canonical_arguments={},
        canonical_args_hash=canonical_json_hash({}),
    )
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    session.scalar.side_effect = [run, row]
    # Receipt writes use the database clock independently of the lease clock.
    session.execute.return_value = MagicMock()
    session.execute.return_value.scalar_one.return_value = now
    return SimpleNamespace(
        run=run, ctx=ctx, row=row, session=session, svc=ApprovalService(lambda: session), now=now
    )


def published(case, effect):
    spec = dict(
        kind="builtin",
        identity=case.row.tool_identity,
        description="Synthetic tool",
        input_schema={"type": "object", "properties": {}},
        effect=effect,
        risk_level="HIGH",
        approval_policy="ALWAYS",
        timeout_seconds=30,
    )
    revision = SimpleNamespace(
        id=case.row.tool_revision_id, spec=spec, spec_hash=canonical_json_hash(spec)
    )
    snapshot = {
        "tools": [{"tool_revision_id": str(revision.id), "tool_spec_hash": revision.spec_hash}]
    }
    version = SimpleNamespace(
        resolved_spec=snapshot, resolved_spec_hash=canonical_json_hash(snapshot)
    )
    case.session.scalar.side_effect = [case.run, case.row, version]
    result = MagicMock()
    result.scalar_one.return_value = case.now
    result.scalars.return_value.all.return_value = [revision]
    case.session.execute.return_value = result


@pytest.mark.parametrize(
    "effect,consumed,allowed",
    [("READ", False, True), ("WRITE", False, False), ("WRITE", True, True)],
)
async def test_success_requires_write_permit_only(case, effect, consumed, allowed):
    published(case, effect)
    if consumed:
        case.row.dispatch_started_at = case.now
    with bind_action_claim(case.run.id, "worker", "logical"):
        receipt = case.svc.complete_execution(
            case.ctx, case.row.id, status=Status.SUCCEEDED, safe_result={"ok": True}
        )
        if allowed:
            assert (await receipt).execution_status == "SUCCEEDED"
            case.session.commit.assert_awaited_once()
        else:
            with pytest.raises(AgentHubError) as error:
                await receipt
            assert error.value.code == "ACTION_NOT_DISPATCHED"
            assert case.row.execution_status == "CLAIMED"
            case.session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    "fault",
    [
        "owner",
        "expired",
        "logical",
        "run",
        "missing",
        "args",
        "attempt",
        "time",
        "decision",
        "state",
        "workspace",
        "version",
        "terminal",
    ],
)
async def test_bad_failure_receipt_cannot_retire_claim(case, fault):
    run, row = case.run, case.row
    if fault == "owner":
        run.execution_owner = "replacement"
    if fault == "expired":
        run.execution_lease_expires_at = case.now
    if fault == "logical":
        row.logical_action_id = row.idempotency_key = "different"
    if fault == "run":
        row.run_id = uuid4()
    if fault == "args":
        row.canonical_arguments = {"changed": True}
    if fault == "attempt":
        row.execution_attempt_count = 2
    if fault == "time":
        row.claimed_at = None
    if fault == "decision":
        row.decision_status = "DENIED"
    if fault == "state":
        row.execution_status = "NOT_STARTED"
    if fault == "workspace":
        row.workspace_id = uuid4()
    if fault == "version":
        row.agent_version_id = uuid4()
    if fault == "terminal":
        run.status = "SUCCEEDED"
    with bind_action_claim(run.id, None if fault == "missing" else "worker", "logical"):
        with pytest.raises(AgentHubError):
            await case.svc.complete_execution(case.ctx, row.id, status=Status.FAILED)
    case.session.commit.assert_not_awaited()
    assert row.executed_at is None


@pytest.mark.parametrize("expired", [True, False])
async def test_consumed_permit_never_becomes_not_dispatched(case, expired):
    case.row.dispatch_started_at = case.now
    if expired:
        case.run.execution_lease_expires_at = case.now
    with bind_action_claim(case.run.id, "worker", "logical"):
        with pytest.raises(AgentHubError):
            await case.svc.complete_execution(
                case.ctx, case.row.id, status=Status.FAILED, failure_code="ACTION_NOT_DISPATCHED"
            )
    assert case.row.execution_status == "CLAIMED" and case.row.failure_code is None
    case.session.commit.assert_not_awaited()


@pytest.mark.parametrize("conclusion", ["CONFIRMED_SUCCEEDED", "CONFIRMED_NOT_EXECUTED"])
@pytest.mark.parametrize("unknown", [True, False])
async def test_reconciliation_preserves_unresolved_child(case, conclusion, unknown):
    run = case.run
    run.status = "NEEDS_ATTENTION"
    run.execution_owner = None
    run.failure_code = "ACTION_RECONCILIATION_REQUIRED"
    run.subtask_checkpoints = {"results": {"child": {"trace": {"unknown": unknown}}}}
    case.row.execution_status = conclusion
    case.session.scalars.return_value = [case.row]
    case.session.scalar.side_effect = [None]  # No prior terminal event.
    assert await _close_reconciled_run(case.session, run, case.now)
    assert run.completed_at == case.now
    if unknown:
        assert run.status == "NEEDS_ATTENTION" and run.failure_code == "UNKNOWN_OUTCOME"
        assert run.final_output == "done"
    else:
        assert run.status == ("SUCCEEDED" if conclusion == "CONFIRMED_SUCCEEDED" else "FAILED")


@pytest.mark.parametrize("existing_event", [True, False])
async def test_replay_with_unknown_child_records_only_missing_terminal_event(case, existing_event):
    run, session = case.run, case.session
    run.status = "NEEDS_ATTENTION"
    run.execution_owner = run.execution_lease_expires_at = None
    run.failure_code = "ACTION_RECONCILIATION_REQUIRED"
    run.subtask_checkpoints = {"results": {"child": {"trace": {"unknown": True}}}}
    run.model_step_count = run.tool_call_count = 1
    case.row.execution_status = "CONFIRMED_NOT_EXECUTED"
    session.scalars.return_value = [case.row]
    reads = [run, case.row, "OWNER", case.now]
    if existing_event:
        session.scalar.side_effect = [*reads, uuid4()]
    else:
        # Terminal lookup, then event store's latest-sequence lookup.
        session.scalar.side_effect = [*reads, None, None, *reads]

    async def replay():
        return await case.svc.reconcile(
            case.ctx, case.row.id, conclusion=Status.CONFIRMED_NOT_EXECUTED,
            manual=True, note="checked",
        )

    assert await replay() is case.row
    assert run.status == "NEEDS_ATTENTION" and run.final_output == "done"
    if existing_event:
        assert run.failure_code == "ACTION_RECONCILIATION_REQUIRED" and run.completed_at is None
        session.add.assert_not_called()
        session.commit.assert_not_awaited()
        return
    assert await replay() is case.row
    session.add.assert_called_once()
    event = session.add.call_args.args[0]
    assert event.event_type == "run.failed" and event.payload["status"] == run.status
    assert event.payload["failure_code"] == run.failure_code == "UNKNOWN_OUTCOME"
    assert run.completed_at == case.now
    session.commit.assert_awaited_once()


async def test_reconciliation_locks_with_child_evidence(case):
    case.row.execution_status = "CONFIRMED_SUCCEEDED"
    case.session.scalar.side_effect = [case.run, case.row, "OWNER"]
    await case.svc.reconcile(
        case.ctx, case.row.id, conclusion=Status.CONFIRMED_SUCCEEDED, manual=True, note="checked"
    )
    run_sql, approval_sql = [str(call.args[0]) for call in case.session.scalar.await_args_list[:2]]
    assert "agent_runs.subtask_checkpoints" in run_sql and "FOR UPDATE" in run_sql
    assert "approvals.id" in approval_sql and "FOR UPDATE" in approval_sql
    case.session.commit.assert_not_awaited()


@pytest.mark.parametrize("fault", [None, "expiry", "tamper", "unknown_child", "not_started_twice"])
async def test_admission_rechecks_after_approval_lock(case, fault):
    row = case.row
    row.execution_status = "NOT_STARTED"
    row.claimed_at = None
    row.execution_attempt_count = 1 if fault == "not_started_twice" else 0
    if fault == "tamper":
        row.canonical_arguments = {"other": True}
    if fault == "unknown_child":
        case.run.subtask_checkpoints = {"results": {"child": {"trace": {"unknown": True}}}}

    def lock_sequence():
        yield case.run
        yield None
        if fault == "expiry":
            case.run.execution_lease_expires_at = case.now
        yield row

    case.session.scalar.side_effect = lock_sequence()
    with bind_action_claim(case.run.id, "worker", row.logical_action_id):
        claimed = await case.svc.claim_execution(case.ctx, row.id)
    if fault is not None:
        assert claimed is None and row.execution_status == "NOT_STARTED"
        case.session.commit.assert_not_awaited()
    else:
        assert claimed is row and row.execution_status == "CLAIMED"
        assert row.execution_attempt_count == 1 and row.claimed_at is not None
        assert row.dispatch_started_at is None
        case.session.commit.assert_awaited_once()


@pytest.mark.parametrize("status", [Status.SUCCEEDED, Status.FAILED, Status.UNKNOWN_OUTCOME])
async def test_consumed_write_after_cancel_preserves_actual_outcome(case, status):
    case.run.status = "CANCEL_REQUESTED"
    case.row.dispatch_started_at = case.now
    with bind_action_claim(case.run.id, "worker", "logical"):
        result = await case.svc.complete_execution(case.ctx, case.row.id, status=status)
    assert result.execution_status == status
    assert result.dispatch_started_at == case.now
    case.session.commit.assert_awaited_once()


@pytest.mark.parametrize("status", [Status.SUCCEEDED, Status.FAILED, Status.UNKNOWN_OUTCOME])
async def test_expired_worker_cannot_publish_even_after_send(case, status):
    case.run.execution_lease_expires_at = case.now
    case.row.dispatch_started_at = case.now
    with bind_action_claim(case.run.id, "worker", "logical"):
        with pytest.raises(AgentHubError) as exc:
            await case.svc.complete_execution(case.ctx, case.row.id, status=status)
    assert exc.value.code == "ACTION_OWNER_MISMATCH"
    assert case.row.execution_status == "CLAIMED" and case.row.dispatch_started_at == case.now
    case.session.commit.assert_not_awaited()


@pytest.mark.parametrize("status", [Status.SUCCEEDED, Status.FAILED, Status.UNKNOWN_OUTCOME])
async def test_detached_reports_can_only_raise_uncertainty(case, status):
    case.run.status = "WAITING_APPROVAL"
    case.run.execution_owner = case.run.execution_lease_expires_at = None
    completion = case.svc.complete_execution(case.ctx, case.row.id, status=status)
    if status == Status.UNKNOWN_OUTCOME:
        assert (await completion).execution_status == status
        case.session.commit.assert_awaited_once()
    else:
        with pytest.raises(AgentHubError):
            await completion
        case.session.commit.assert_not_awaited()


@pytest.mark.parametrize(
    "terminal",
    ["UNKNOWN_OUTCOME", "FAILED", "SUCCEEDED", "CONFIRMED_NOT_EXECUTED", "CONFIRMED_SUCCEEDED"],
)
async def test_late_duplicate_preserves_terminal_evidence(case, terminal):
    case.row.execution_status = terminal
    case.row.safe_result = {"original": True}
    with bind_action_claim(case.run.id, "old", "logical"):
        result = await case.svc.complete_execution(case.ctx, case.row.id, status=Status.SUCCEEDED)
    assert result.execution_status == terminal and result.safe_result == {"original": True}
    case.session.commit.assert_not_awaited()


@pytest.mark.parametrize("fault", ["decision", "logical", "attempt", "claim_time", "version"])
async def test_manual_declaration_requires_original_claim(case, fault):
    case.row.execution_status = "UNKNOWN_OUTCOME"
    if fault == "decision":
        case.row.decision_status = "DENIED"
    if fault == "logical":
        case.row.idempotency_key = "different"
    if fault == "attempt":
        case.row.execution_attempt_count = 0
    if fault == "claim_time":
        case.row.claimed_at = None
    if fault == "version":
        case.row.agent_version_id = uuid4()
    case.session.scalar.side_effect = [case.run, case.row, "OWNER", case.now]
    with pytest.raises(AgentHubError) as exc:
        await case.svc.reconcile(
            case.ctx,
            case.row.id,
            conclusion=Status.CONFIRMED_SUCCEEDED,
            manual=True,
            note="checked",
        )
    assert exc.value.code == "ACTION_NOT_CLAIMED"
    assert case.row.execution_status == "UNKNOWN_OUTCOME"
    case.session.commit.assert_not_awaited()


@pytest.mark.parametrize("status", ["WAITING_APPROVAL", "RUNNING"])
async def test_direct_reservation_can_report_unknown_without_dispatch_authority(case, status):
    row, run = case.row, case.run
    row.execution_status = "NOT_STARTED"
    row.claimed_at = None
    row.execution_attempt_count = 0
    run.status = status
    run.execution_owner = run.execution_lease_expires_at = None
    case.session.scalar.side_effect = [run, None, row, run, row]
    claimed = await case.svc.claim_execution(case.ctx, row.id)
    assert claimed is row and claimed.dispatch_started_at is None
    assert not await case.svc.authorize_dispatch(
        case.ctx, claimed, run_id=run.id, owner=None, consume=True
    )
    result = await case.svc.complete_execution(
        case.ctx, row.id, status=Status.UNKNOWN_OUTCOME, failure_code="ACTION_OUTCOME_UNKNOWN"
    )
    assert result.execution_status == "UNKNOWN_OUTCOME"
    assert result.execution_attempt_count == 1 and result.dispatch_started_at is None
    assert case.session.commit.await_count == 2


async def test_cancel_before_send_allows_explicit_non_dispatch(case):
    case.run.status = "CANCEL_REQUESTED"
    with bind_action_claim(case.run.id, "worker", "logical"):
        result = await case.svc.complete_execution(
            case.ctx, case.row.id, status=Status.FAILED, failure_code="ACTION_NOT_DISPATCHED"
        )
    assert result.execution_status == "FAILED" and result.dispatch_started_at is None
    case.session.commit.assert_awaited_once()
