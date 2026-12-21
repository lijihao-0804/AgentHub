"""Offline evidence conflicts at the claim and reconciliation boundaries."""

import pytest

from packages.agent_runtime.models import AgentRunEvent
from packages.approvals.contracts import ApprovalDecisionStatus, compute_logical_action_id
from packages.approvals.contracts import ApprovalExecutionStatus as Status
from packages.approvals.reconciliation import _reconcile_locked
from packages.approvals.service import ApprovalService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.execution_context.dispatch import bind_action_claim
from tests.unit.test_arch_approval_receipts import case as case
from tests.unit.test_arch_dispatch_fence import _case
from tests.unit.test_rt06_approvals import approval_evidence, context

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("phase", ["claim", "dispatch"])
async def test_residual_receipt_blocks_send(case, phase):
    row, run = case.row, case.run
    row.safe_result = {"receipt": "previous"}
    if phase == "claim":
        row.execution_status = "NOT_STARTED"
        row.execution_attempt_count = 0
        row.claimed_at = None
        case.session.scalar.side_effect = [run, None, row]
        with bind_action_claim(run.id, "worker", row.logical_action_id):
            assert await case.svc.claim_execution(case.ctx, row.id) is None
    else:
        case.session.scalar.side_effect = [run, row, None]
        assert not await case.svc.authorize_dispatch(
            case.ctx, row, run_id=run.id, owner="worker", consume=True
        )
    case.session.commit.assert_not_awaited()


@pytest.mark.parametrize("batch,lost", [(1, False), (0, False), (1, True)])
async def test_claim_cannot_substitute_rehashed_arguments(batch, lost):
    graph, state, row = _case()
    state.update(approval_batch_version=batch, model_round_count=1)
    state["action_calls"][0]["call"]["proposal_ordinal"] = 0
    row.logical_action_id = row.idempotency_key = compute_logical_action_id(
        workspace_id=graph.run.workspace_id,
        run_id=graph.run.id,
        tool_revision_id=row.tool_revision_id,
        canonical_args_hash=row.canonical_args_hash,
        proposal_ordinal=1000,
    )
    service = graph.service.approval_service
    original = service.claim_execution.side_effect

    async def changed(*args):
        claim = await original(*args)
        claim.canonical_arguments = {"changed": True}
        claim.canonical_args_hash = canonical_json_hash(claim.canonical_arguments)
        if lost:
            claim.execution_status = "SUCCEEDED"
            claim.safe_result = {"receipt": "other"}
            service.get.return_value = claim
            return None
        return claim

    service.claim_execution.side_effect = changed
    result = await graph.action_execute(state)
    graph.service.action_runtime.execute.assert_not_awaited()
    service.authorize_dispatch.assert_not_awaited()
    assert result["run_status"] == "NEEDS_ATTENTION"


async def test_wall_timeout_allows_immediate_manual_reconciliation(case):
    run, row = case.run, case.row
    run.status = "WAITING_APPROVAL"
    run.execution_owner = run.execution_lease_expires_at = None
    run.model_step_count = run.tool_call_count = 1
    run.waiting_approval_id = row.id
    case.session.scalar.side_effect = None
    case.session.scalar.return_value = None
    await _reconcile_locked(case.session, run, False, wall_expired=True, approvals=[row])
    assert run.status == "NEEDS_ATTENTION" and row.execution_status == "UNKNOWN_OUTCOME"
    case.session.scalar.side_effect = [run, row, "OWNER", case.now, None, None]
    case.session.scalars.return_value = [row]
    await case.svc.reconcile(
        case.ctx, row.id, conclusion=Status.CONFIRMED_NOT_EXECUTED, manual=True, note="checked"
    )
    assert run.status == "FAILED"


async def test_replay_cannot_close_with_contradictory_confirmation(case):
    run, row = case.run, case.row
    run.model_step_count = run.tool_call_count = 1
    run.status = "NEEDS_ATTENTION"
    run.failure_code = "ACTION_RECONCILIATION_REQUIRED"
    row.execution_status = "UNKNOWN_OUTCOME"
    case.session.scalar.side_effect = [run, row, "OWNER", case.now] * 2 + [None, None]
    case.session.scalars.return_value = [row]
    kwargs = dict(conclusion=Status.CONFIRMED_SUCCEEDED, manual=True, note="checked")
    await case.svc.reconcile(case.ctx, row.id, **kwargs)
    run.execution_owner = run.execution_lease_expires_at = None
    row.safe_result["reconciliation"]["conclusion"] = "CONFIRMED_NOT_EXECUTED"
    await case.svc.reconcile(case.ctx, row.id, **kwargs)
    assert run.status == "NEEDS_ATTENTION"
    case.session.commit.assert_awaited_once()


@pytest.mark.parametrize("status", ["RUNNING", "WAITING_APPROVAL"])
async def test_decision_records_unknown_child_terminal_boundary(case, status):
    run, row, session = case.run, case.row, case.session
    run.status = status
    run.waiting_approval_id = row.id
    run.model_step_count = run.tool_call_count = 1
    run.event_log_complete = True
    run.subtask_checkpoints = {"results": {"child": {"trace": {"unknown": True}}}}
    row.decision_status = "PENDING"
    row.execution_status = "NOT_STARTED"
    row.claimed_at = None
    row.execution_attempt_count = 0
    session.scalar.side_effect = [run, "MEMBER", "APPROVER", case.now, None]
    session.scalars.return_value = [row]
    svc = ApprovalService(lambda: session, approval_evidence=approval_evidence())
    _, active, actual = await svc.decide_batch(
        context(run.workspace_id), [row.id], decision=ApprovalDecisionStatus.APPROVED
    )
    assert actual == "NEEDS_ATTENTION" and run.failure_code == "UNKNOWN_OUTCOME"
    assert active is run.waiting_approval_id is None and not run.resume_pending
    assert run.completed_at == case.now and not run.event_log_complete
    (event,) = [
        call.args[0]
        for call in session.add.call_args_list
        if isinstance(call.args[0], AgentRunEvent)
    ]
    assert event.event_type == "run.failed"
    assert event.payload["status"] == actual
    assert event.payload["failure_code"] == run.failure_code
    assert session.method_calls.index(("add", (event,), {})) < session.method_calls.index(
        ("commit", (), {})
    )
    session.commit.assert_awaited_once()
