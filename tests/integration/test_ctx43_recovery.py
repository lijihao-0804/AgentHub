"""P3: a lost acknowledgement must not turn checkpoint recovery into another write."""

import os

import pytest

from packages.agent_runtime.adapters.langgraph import PostgresCheckpointProbe
from packages.approvals.reconciliation import ApprovalReconciliationService
from packages.tools.actions import ActionRuntime, CreateTicketActionExecutor
from tests.integration.test_approval_resume_and_binding_safety import _service
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.integration.test_rt06_approval_round import _approve, _load, _round

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip(),
        reason="isolated PostgreSQL required",
    ),
]


async def test_committed_ticket_lost_reply_reopens_for_read_only_reconciliation(
    db_factory, monkeypatch
):
    case = await _round(db_factory)
    await _approve(case)
    execute = ActionRuntime.execute
    dispatches = []
    committed = []
    model_calls = case.gateway.calls

    async def lose_first_reply(runtime, *args, **kwargs):
        # Count every dispatch across fresh services. The ticket's unique key alone
        # would hide an unsafe retry that happened to return the same ticket.
        dispatches.append(kwargs["idempotency_key"])
        result = await execute(runtime, *args, **kwargs)
        if len(dispatches) == 1 and result.status == "SUCCEEDED":
            committed.append(result.data["ticket_id"])
            raise ConnectionError("synthetic reply loss after ticket commit")
        return result

    monkeypatch.setattr(ActionRuntime, "execute", lose_first_reply)
    interrupted = await case.service.resume(case.ctx, run_id=case.run_id, approval_id=case.ids[0])
    assert interrupted.status == "NEEDS_ATTENTION"
    assert interrupted.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    _, (first, sibling), (ticket,) = await _load(case)
    assert committed == [str(ticket.id)]
    assert ticket.idempotency_key == first.idempotency_key == first.logical_action_id
    assert first.execution_status == "UNKNOWN_OUTCOME"
    assert first.dispatch_started_at is not None
    assert sibling.execution_status == "NOT_STARTED"

    reopened = _service(db_factory, case.gateway)
    worker = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(reopened.checkpoint_adapter)
    )
    recovered = await worker.reconcile_run(case.ctx, case.run_id)
    assert recovered.status == "NEEDS_ATTENTION" and not recovered.resume_pending
    reader = CreateTicketActionExecutor(db_factory)
    for approval_id in case.ids:
        approval = await reopened.approval_service.get(case.ctx, approval_id)
        receipt = await reader.reconcile(case.ctx, idempotency_key=approval.idempotency_key)
        if approval_id == first.id:
            assert receipt.status == "SUCCEEDED"
            assert receipt.data["ticket_id"] == str(ticket.id)
            assert receipt.data["ticket_ref"] == ticket.ticket_ref
        else:
            # A missing ledger row cannot establish a negative receipt.
            assert receipt.status == "UNKNOWN_OUTCOME" and receipt.data is None
        assert await reopened.approval_service.claim_execution(case.ctx, approval_id) is None
        replay = await _service(db_factory, case.gateway).resume(
            case.ctx, run_id=case.run_id, approval_id=approval_id
        )
        assert replay.status == "NEEDS_ATTENTION"

    # Looking up an effect neither records a human decision nor releases the sibling.
    run, rows, (remaining,) = await _load(case)
    assert run.status == "NEEDS_ATTENTION" and run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert not run.resume_pending and run.execution_owner is None
    assert all(row.decision_status == "APPROVED" for row in rows)
    assert [row.execution_status for row in rows] == ["UNKNOWN_OUTCOME", "NOT_STARTED"]
    assert [row.execution_attempt_count for row in rows] == [1, 0]
    assert remaining.id == ticket.id and remaining.version == ticket.version
    assert dispatches == [ticket.idempotency_key]
    assert case.gateway.calls == model_calls
