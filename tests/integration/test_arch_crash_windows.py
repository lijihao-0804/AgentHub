"""C04. Kill a separate worker at actual Approval transaction boundaries."""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.adapters.langgraph import (
    PostgresCheckpointProbe,
    configure_windows_asyncio_policy,
)
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.approvals import (
    Approval,
    ApprovalDecisionStatus,
    ApprovalExecutionStatus,
    ApprovalReconciliationService,
)
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.tools.actions import ActionRegistry, CreateTicketActionExecutor
from tests.integration.test_approval_reconcile import _read as _audit_state
from tests.integration.test_approval_reconcile import _workspace_context
from tests.integration.test_approval_resume_and_binding_safety import _seed_approval, _service
from tests.integration.test_m5a_approval_runtime import (
    TEST_DATABASE_URL,
    ScriptedApprovalGateway,
    _async_database_url,
)
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.integration.test_review_approval_crash import _local_pg, _read

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not _local_pg(), reason="disposable loopback PostgreSQL required"),
]
_EXIT = {"proposal": 84, "receipt": 85, "manual": 86}


def _runtime(factory, gateway, calls):
    class CountedTicket(CreateTicketActionExecutor):
        async def execute(self, *args, **kwargs):
            # Count sends before the executor can deduplicate by idempotency key.
            with calls.open("a", encoding="utf-8") as log:
                print(kwargs["idempotency_key"], file=log)
            return await super().execute(*args, **kwargs)

    runtime = _service(factory, gateway)
    runtime.action_runtime.registry = ActionRegistry(
        session_factory=factory, overrides={"create_ticket": CountedTicket(factory)}
    )
    return runtime


async def _child(data):
    if not _local_pg():
        raise RuntimeError("disposable loopback PostgreSQL required")
    point = data["point"]
    run_id = UUID(data["run"])
    ctx = WorkspaceExecutionContext.model_validate(data["context"])
    engine, factory = create_database(_async_database_url(TEST_DATABASE_URL))

    class InterruptedSession(AsyncSession):
        async def commit(self):
            # Only the child's ApprovalService uses this session. Read back the
            # actual SQL write inside its transaction, before the driver commits.
            await self.flush()
            row = (
                await self.execute(
                    select(Approval.execution_status, Approval.safe_result).where(
                        Approval.run_id == run_id, Approval.workspace_id == UUID(ctx.workspace_id)
                    )
                )
            ).one()
            if point == "receipt" and row.execution_status == "SUCCEEDED":
                assert row.safe_result["ticket_id"]
                os._exit(_EXIT[point])
            await super().commit()
            if point == "proposal" and row.execution_status == "NOT_STARTED":
                os._exit(_EXIT[point])
            if point == "manual" and row.execution_status == "CONFIRMED_SUCCEEDED":
                os._exit(_EXIT[point])

    gateway = ScriptedApprovalGateway()
    runtime = _runtime(factory, gateway, Path(data["calls"]))
    runtime.approval_service.session_factory = async_sessionmaker(
        engine, class_=InterruptedSession, expire_on_commit=False
    )
    if point == "proposal":
        first = gateway.responses[0]
        call = replace(first.tool_calls[0], arguments=data["arguments"])
        gateway.responses[0] = replace(first, tool_calls=(call,))
        await runtime.execute_prepared_run(ctx, run_id=run_id)
    elif point == "receipt":
        gateway.calls = 1
        await runtime.resume(ctx, run_id=run_id, approval_id=UUID(data["approval"]))
    else:
        await runtime.approval_service.reconcile(
            ctx,
            UUID(data["approval"]),
            conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
            manual=True,
            note="Verified the synthetic ticket by its idempotency key",
            receipt={"ticket_id": data["ticket"]},
        )
    raise AssertionError(f"did not reach {point} boundary")


async def _interrupt(point, ctx, run_id, calls, **extra):
    payload = dict(
        point=point, context=ctx.model_dump(mode="json"), run=str(run_id), calls=str(calls), **extra
    )
    child = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.integration.test_arch_crash_windows"],
        cwd=Path(__file__).resolve().parents[2],
        input=json.dumps(payload).encode(),
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert child.returncode == _EXIT[point], child.stderr.decode(errors="replace")[-2500:]


async def _recover(factory, ctx, runtime, run):
    async with factory.begin() as session:
        locked = await session.get(AgentRun, run.id, with_for_update=True)
        assert locked.execution_owner and locked.execution_owner == run.execution_owner
        locked.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    worker = ApprovalReconciliationService(
        factory, checkpoint_probe=PostgresCheckpointProbe(runtime.checkpoint_adapter)
    )
    recovered = await worker.reconcile_run(ctx, run.id)
    assert recovered.execution_owner is recovered.execution_lease_expires_at is None
    assert recovered.status == "NEEDS_ATTENTION" and not recovered.resume_pending
    return recovered


async def test_proposal_committed_before_interrupt_is_not_a_resume_token(db_factory, tmp_path):
    base, gateway = await _seed_approval(db_factory)
    ctx = await _workspace_context(db_factory, base["user"].id, base["workspace_id"])
    calls = tmp_path / "dispatches"
    runtime = _runtime(db_factory, gateway, calls)
    run = await runtime.prepare_run(
        ctx, agent_version_id=base["version"].id, input_text="controlled action"
    )
    await _interrupt(
        "proposal", ctx, run.id, calls, arguments=gateway.responses[0].tool_calls[0].arguments
    )
    stranded, proposal, tickets = await _read(db_factory, run.id)
    assert stranded.status == "RUNNING" and stranded.waiting_approval_id is None
    assert proposal.decision_status == "PENDING" and not tickets
    adapter = runtime.checkpoint_adapter
    async with adapter.checkpointer() as saver:
        head = await saver.aget_tuple(adapter.config_for_run(run.workspace_id, run.id))
    assert head is not None
    assert not any(channel == "__interrupt__" for _, channel, _ in head.pending_writes or ())
    recovered = await _recover(db_factory, ctx, runtime, stranded)
    assert recovered.failure_code == "APPROVAL_CHECKPOINT_INVALID"
    replay = await runtime.resume(ctx, run_id=run.id, approval_id=proposal.id)
    assert replay.status == "NEEDS_ATTENTION"
    _, same, tickets = await _read(db_factory, run.id)
    assert same.id == proposal.id and same.execution_status == "NOT_STARTED"
    assert same.execution_attempt_count == 0 and not tickets and not calls.exists()
    assert gateway.calls == 0


async def test_lost_receipt_then_lost_manual_ack_never_resends(db_factory, tmp_path):
    base, gateway = await _seed_approval(db_factory)
    ctx = await _workspace_context(db_factory, base["user"].id, base["workspace_id"])
    calls = tmp_path / "dispatches"
    runtime = _runtime(db_factory, gateway, calls)
    waiting = await runtime.run(
        ctx, agent_version_id=base["version"].id, input_text="controlled action"
    )
    assert waiting.status == "WAITING_APPROVAL"
    run_id = waiting.run_id
    _, proposal, _ = await _read(db_factory, run_id)
    await runtime.approval_service.decide(
        ctx, proposal.id, decision=ApprovalDecisionStatus.APPROVED
    )
    await _interrupt("receipt", ctx, run_id, calls, approval=str(proposal.id))
    stranded, action, tickets = await _read(db_factory, run_id)
    (ticket,) = tickets
    assert ticket.idempotency_key == action.idempotency_key == proposal.idempotency_key
    assert action.execution_status == "CLAIMED" and action.dispatch_started_at is not None
    assert action.safe_result is action.executed_at is None
    recovered = await _recover(db_factory, ctx, runtime, stranded)
    assert recovered.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    _, unknown, _ = await _read(db_factory, run_id)
    assert unknown.execution_status == "UNKNOWN_OUTCOME"
    assert unknown.execution_attempt_count == 1
    replay = await runtime.resume(ctx, run_id=run_id, approval_id=proposal.id)
    assert replay.status == "NEEDS_ATTENTION"
    await _interrupt("manual", ctx, run_id, calls, approval=str(proposal.id), ticket=str(ticket.id))
    args = (db_factory, proposal.id, run_id, base["workspace_id"])
    confirmed, before, _, audits = await _audit_state(*args)
    assert confirmed.execution_status == "CONFIRMED_SUCCEEDED" and len(audits) == 1
    assert before.status == "NEEDS_ATTENTION" and before.final_output is None
    restarted = _runtime(db_factory, gateway, calls)
    await restarted.approval_service.reconcile(
        ctx, proposal.id, conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED, manual=True
    )
    with pytest.raises(AgentHubError) as conflict:
        await restarted.approval_service.reconcile(
            ctx, proposal.id, conclusion=ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED, manual=True
        )
    assert conflict.value.code == "APPROVAL_ALREADY_RECONCILED"
    replay = await restarted.resume(ctx, run_id=run_id, approval_id=proposal.id)
    assert replay.status == "NEEDS_ATTENTION"
    stored, final, tickets, logs = await _audit_state(*args)
    assert stored.safe_result == confirmed.safe_result and stored.execution_attempt_count == 1
    assert final.completed_at == recovered.completed_at and not final.resume_pending
    assert [log.id for log in logs] == [audits[0].id]
    assert [row.id for row in tickets] == [ticket.id]
    assert calls.read_text().splitlines() == [proposal.idempotency_key]
    assert gateway.calls == 1
    async with db_factory() as session:
        events = await session.scalars(
            select(AgentRunEvent).where(
                AgentRunEvent.agent_run_id == run_id,
                AgentRunEvent.event_type.in_(("run.failed", "run.completed", "run.cancelled")),
            )
        )
        (terminal,) = events.all()
        assert terminal.payload["status"] == "NEEDS_ATTENTION"


if __name__ == "__main__":
    configure_windows_asyncio_policy()
    asyncio.run(_child(json.load(sys.stdin)))
