"""Isolated PostgreSQL coverage for stale proposals and manual reconciliation."""

import pytest
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.approvals import ApprovalExecutionStatus
from packages.approvals.models import Approval
from packages.core.errors.exceptions import AgentHubError
from tests.integration import test_approval_reconcile as cases

db_factory = cases.db_factory
migrated_database = cases.migrated_database
pytestmark = [*cases.pytestmark, pytest.mark.asyncio]


async def test_recovered_worker_cannot_insert_proposal(db_factory):
    _, ctx, svc, run, action = await cases._unknown_outcome(db_factory)
    with pytest.raises(AgentHubError) as exc:
        await svc.create_or_get(
            ctx,
            run_id=run.id,
            owner="lost-worker",
            agent_version_id=action.agent_version_id,
            tool_revision_id=action.tool_revision_id,
            tool_identity=action.tool_identity,
            arguments=action.canonical_arguments,
            input_schema=cases._tool_spec()["input_schema"],
            proposal_ordinal=9999,
        )
    assert exc.value.code == "RUN_EXECUTION_LEASE_LOST"
    async with db_factory() as session:
        assert list(
            await session.scalars(select(Approval.id).where(Approval.run_id == run.id))
        ) == [action.id]


async def test_manual_confirmation_preserves_event_until_child_resolves(db_factory):
    base, ctx, svc, run, action = await cases._unknown_outcome(db_factory)

    async def events():
        async with db_factory() as session:
            return list(
                (
                    await session.execute(
                        select(AgentRunEvent.sequence, AgentRunEvent.payload)
                        .where(AgentRunEvent.agent_run_id == run.id)
                        .order_by(AgentRunEvent.sequence)
                    )
                ).all()
            )

    async def declare():
        return await svc.reconcile(
            ctx,
            action.id,
            conclusion=ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED,
            manual=True,
            note="Checked synthetic ledger",
        )

    before = await events()
    assert before[-1].payload["status"] == run.status == "NEEDS_ATTENTION"
    assert before[-1].payload["failure_code"] == run.failure_code
    async with db_factory() as session:
        stored = await session.get(AgentRun, run.id)
        stored.subtask_checkpoints = {"results": {"child": {"trace": {"unknown": True}}}}
        await session.commit()
    await declare()
    await declare()
    row, current, _, audits = await cases._read(db_factory, action.id, run.id, base["workspace_id"])
    assert row.execution_status == "CONFIRMED_NOT_EXECUTED"
    assert current.status == run.status and current.failure_code == run.failure_code
    assert current.completed_at == run.completed_at and await events() == before
    assert len(audits) == 1
    assert audits[0].safe_metadata["previous_run"] == audits[0].safe_metadata["run"]
    async with db_factory() as session:
        stored = await session.get(AgentRun, run.id)
        stored.subtask_checkpoints = {}
        await session.commit()
    await declare()
    await declare()
    after = await events()
    assert after[:-1] == before
    _, current, _, audits = await cases._read(db_factory, action.id, run.id, base["workspace_id"])
    assert after[-1].payload["status"] == current.status == "FAILED"
    assert after[-1].payload["failure_code"] == current.failure_code == "CONFIRMED_NOT_EXECUTED"
    assert current.completed_at > run.completed_at and len(audits) == 1
