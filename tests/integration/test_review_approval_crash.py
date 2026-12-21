"""Process death at approval commit boundaries. Only run on disposable local PG."""

import asyncio
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url

from packages.agent_runtime.adapters.langgraph import (
    PostgresCheckpointProbe,
    configure_windows_asyncio_policy,
    interrupt_payloads,
)
from packages.agent_runtime.models import AgentRun
from packages.approvals import Approval, ApprovalDecisionStatus, ApprovalReconciliationService
from packages.approvals.contracts import compute_logical_action_id
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.database import create_database
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.tools.actions import CreateTicketActionExecutor
from packages.tools.models import Ticket
from tests.integration.test_approval_reconcile import _workspace_context
from tests.integration.test_approval_resume_and_binding_safety import _seed_approval, _service
from tests.integration.test_m5a_approval_runtime import (
    TEST_DATABASE_URL,
    ScriptedApprovalGateway,
    _async_database_url,
)
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database


def _local_pg():
    if not TEST_DATABASE_URL:
        return False
    url = make_url(TEST_DATABASE_URL)
    return (
        url.drivername in {"postgresql", "postgresql+asyncpg"}
        and url.host in {"localhost", "127.0.0.1", "::1"}
        and not {"host", "hostaddr", "service"}.intersection(url.query)
    )


pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not _local_pg(), reason="disposable loopback PostgreSQL required"),
]
_EXIT = {"interrupt": 81, "waiting": 82, "success": 83}


def _record_dispatch(patch, path):
    # Count calls before idempotency lookup, including a retry returning the same ticket.
    execute = CreateTicketActionExecutor.execute

    async def counted(self, *args, **kwargs):
        with path.open("a", encoding="utf-8") as log:
            print(kwargs["idempotency_key"], file=log)
        return await execute(self, *args, **kwargs)

    patch.setattr(CreateTicketActionExecutor, "execute", counted)


async def _child(data):
    if not _local_pg():
        raise RuntimeError("local test database required")
    engine, factory = create_database(_async_database_url(TEST_DATABASE_URL))
    ctx = WorkspaceExecutionContext.model_validate(data["context"])
    run_id = UUID(data["run"])
    point = data["point"]
    gateway = ScriptedApprovalGateway()
    service = _service(factory, gateway)
    with pytest.MonkeyPatch.context() as patch:
        _record_dispatch(patch, Path(data["calls"]))
        if point == "success":
            gateway.calls = 1
            complete = service.approval_service.complete_execution

            async def after_commit(*args, **kwargs):
                row = await complete(*args, **kwargs)
                assert row.execution_status == "SUCCEEDED" and row.safe_result
                # action_execute has not returned its update to LangGraph.
                os._exit(_EXIT["success"])

            patch.setattr(service.approval_service, "complete_execution", after_commit)
            result = await service.resume(ctx, run_id=run_id, approval_id=UUID(data["approval"]))
        else:
            first = gateway.responses[0]
            call = replace(first.tool_calls[0], arguments=data["arguments"])
            gateway.responses[0] = replace(first, tool_calls=(call,))
            waiting = service._waiting_result

            async def stop_wait(*args, **kwargs):
                if point == "interrupt":
                    os._exit(_EXIT["interrupt"])
                result = await waiting(*args, **kwargs)
                assert result.status == "WAITING_APPROVAL"
                os._exit(_EXIT["waiting"])

            patch.setattr(service, "_waiting_result", stop_wait)
            result = await service.execute_prepared_run(ctx, run_id=run_id)
    await engine.dispose()
    raise AssertionError((point, result.status, result.failure_code))


async def _crash(point, ctx, run_id, calls, **extra):
    data = dict(
        point=point, context=ctx.model_dump(mode="json"), run=str(run_id), calls=str(calls), **extra
    )
    process = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "tests.integration.test_review_approval_crash"],
        cwd=Path(__file__).resolve().parents[2],
        input=json.dumps(data).encode(),
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert process.returncode == _EXIT[point], process.stderr.decode(errors="replace")[-2500:]


async def _read(factory, run_id):
    async with factory() as session:
        run = await session.get(AgentRun, run_id)
        (approval,) = (
            await session.scalars(select(Approval).where(Approval.run_id == run_id))
        ).all()
        tickets = (
            await session.scalars(select(Ticket).where(Ticket.workspace_id == run.workspace_id))
        ).all()
        return run, approval, tickets


async def _check_boundary(adapter, run, approval, point, tickets):
    assert run.execution_owner and run.execution_lease_expires_at > datetime.now(UTC)
    assert run.status == ("WAITING_APPROVAL" if point == "waiting" else "RUNNING")
    if point != "success":
        assert run.waiting_approval_id == (approval.id if point == "waiting" else None)
    async with adapter.checkpointer() as saver:
        latest = await saver.aget_tuple(adapter.config_for_run(run.workspace_id, run.id))
    assert latest is not None
    state = latest.checkpoint["channel_values"]
    assert state["run_id"] == str(run.id)
    assert state["agent_version_id"] == str(approval.agent_version_id) == str(run.agent_version_id)
    assert latest.pending_writes is not None
    writes = latest.pending_writes
    if point == "success":
        assert not writes
        assert {key for key in state if key.startswith("branch:to:")} == {
            "branch:to:action_execute"
        }
        (action,) = state["action_calls"]
        assert action["approval_id"] == str(approval.id)
        call = action["call"]
        (ticket,) = tickets
        assert approval.execution_status == "SUCCEEDED"
        assert approval.decision_status == "APPROVED"
        assert approval.safe_result["ticket_id"] == str(ticket.id)
        assert approval.safe_result["ticket_ref"] == ticket.ticket_ref
        assert ticket.idempotency_key == approval.idempotency_key
    else:
        assert not tickets
        assert approval.decision_status == "PENDING" and approval.execution_status == "NOT_STARTED"
        assert "branch:to:policy" in state
        (interrupt,) = [value for _, channel, value in writes if channel == "__interrupt__"]
        (payload,) = interrupt_payloads({"__interrupt__": interrupt})
        assert payload["approval_id"] == str(approval.id)
        assert payload["logical_action_id"] == approval.logical_action_id
        (call,) = state["pending_tool_calls"]
    assert call["name"] == approval.tool_identity == "create_ticket"
    assert state["tool_definitions"][call["name"]].revision_id == approval.tool_revision_id
    assert call["arguments"] == approval.canonical_arguments
    assert canonical_json_hash(call["arguments"]) == approval.canonical_args_hash
    assert approval.logical_action_id == compute_logical_action_id(
        workspace_id=run.workspace_id,
        run_id=run.id,
        tool_revision_id=approval.tool_revision_id,
        canonical_args_hash=approval.canonical_args_hash,
        proposal_ordinal=state["model_round_count"] * 1000 + call["proposal_ordinal"],
    )


@pytest.mark.parametrize(
    ("point", "damage"),
    [
        ("interrupt", None),
        ("waiting", None),
        ("interrupt", "identity"),
        ("success", None),
        ("success", "receipt"),
        ("success", "arguments"),
    ],
)
async def test_approval_process_death(db_factory, tmp_path, monkeypatch, point, damage):
    base, gateway = await _seed_approval(db_factory)
    ctx = await _workspace_context(db_factory, base["user"].id, base["workspace_id"])
    service = _service(db_factory, gateway)
    calls = tmp_path / "dispatches.txt"
    calls.touch()
    _record_dispatch(monkeypatch, calls)
    prepared = await service.prepare_run(
        ctx, agent_version_id=base["version"].id, input_text="controlled action"
    )
    run_id = prepared.id
    if point == "success":
        waiting = await service.execute_prepared_run(ctx, run_id=run_id)
        assert waiting.status == "WAITING_APPROVAL", waiting.failure_code
        (_, original, _) = await _read(db_factory, run_id)
        await service.approval_service.decide(
            ctx, original.id, decision=ApprovalDecisionStatus.APPROVED
        )
        await _crash(point, ctx, run_id, calls, approval=str(original.id))
    else:
        await _crash(
            point, ctx, run_id, calls, arguments=gateway.responses[0].tool_calls[0].arguments
        )
    run, approval, tickets = await _read(db_factory, run_id)
    await _check_boundary(service.checkpoint_adapter, run, approval, point, tickets)
    expected = [approval.idempotency_key] if point == "success" else []
    assert calls.read_text().splitlines() == expected

    # Advance only this lease, never the approval deadline or run wall budget.
    async with db_factory.begin() as session:
        locked = await session.get(AgentRun, run_id, with_for_update=True)
        assert locked.execution_owner == run.execution_owner
        locked.execution_lease_expires_at = datetime.now(UTC) - timedelta(days=365)
        row = await session.get(Approval, approval.id, with_for_update=True)
        if damage == "identity":
            row.logical_action_id = uuid4().hex
        elif damage == "receipt":
            row.safe_result = None
        elif damage == "arguments":
            row.canonical_arguments = {**row.canonical_arguments, "subject": "changed"}

    worker = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(service.checkpoint_adapter)
    )
    stats = await worker.reconcile_candidates(batch_size=1)
    assert stats["errors"] == 0
    restored, same, tickets = await _read(db_factory, run_id)
    assert restored.execution_owner is None and restored.execution_lease_expires_at is None
    assert same.id == approval.id
    assert same.execution_status == approval.execution_status
    if damage:
        assert restored.status == "NEEDS_ATTENTION" and not restored.resume_pending
        assert len(tickets) == len(expected)
        assert calls.read_text().splitlines() == expected
        return
    assert restored.status == "WAITING_APPROVAL", restored.failure_code
    assert restored.waiting_approval_id == approval.id
    assert same.logical_action_id == approval.logical_action_id
    assert same.safe_result == approval.safe_result
    assert restored.resume_pending == (point == "success")
    if point != "success":
        await service.approval_service.decide(
            ctx, approval.id, decision=ApprovalDecisionStatus.APPROVED
        )
    gateway.calls = 1
    restarted = _service(db_factory, gateway)
    result = await restarted.resume(ctx, run_id=run_id, approval_id=approval.id)
    assert result.status == "SUCCEEDED", result.failure_code
    assert result.run_id == run_id
    final, executed, tickets = await _read(db_factory, run_id)
    assert final.status == "SUCCEEDED" and final.execution_owner is None
    assert executed.id == approval.id and executed.execution_status == "SUCCEEDED"
    assert executed.execution_attempt_count == 1
    (ticket,) = tickets
    assert executed.safe_result["ticket_id"] == str(ticket.id)
    assert calls.read_text().splitlines() == [approval.idempotency_key]


if __name__ == "__main__":
    configure_windows_asyncio_policy()
    asyncio.run(_child(json.load(sys.stdin)))
