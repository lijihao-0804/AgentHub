import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from packages.agent_runtime.models import AgentRun
from packages.approvals import Approval, ApprovalDecisionStatus
from packages.approvals.reconciliation import ApprovalReconciliationService
from packages.core.execution_context.dispatch import current_dispatch_fence
from packages.mcp.client import McpRemoteError, _Observation
from tests.integration.test_delegated_approvals import _fixture, _propose, _spec
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Isolated PostgreSQL required"),
]


async def test_reconciled_read_cannot_send(db_factory, monkeypatch):
    base, ctx = await _fixture(db_factory, _spec("calculator"))
    service, _, row = await _propose(
        db_factory, base, ctx, identity="calculator", arguments={"expression": "20+22"}
    )
    await service.approval_service.decide(ctx, row.id, decision=ApprovalDecisionStatus.APPROVED)
    ready, release = asyncio.Event(), asyncio.Event()
    obs = _Observation(in_call_phase=True)

    async def handler(*args):
        obs.dispatch_fence = current_dispatch_fence()
        ready.set()
        await release.wait()
        try:
            await obs.authorize_call()
        except McpRemoteError:
            return {"blocked": True}
        return {"value": 42}

    monkeypatch.setattr(service.tool_runtime, "_resolve_handler", lambda definition: handler)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        resumed = tasks.create_task(service.resume(ctx, run_id=row.run_id, approval_id=row.id))
        await ready.wait()
        async with db_factory.begin() as session:
            run = await session.get(AgentRun, row.run_id, with_for_update=True)
            assert run.physical_read_count == 1
            assert (await session.get(Approval, row.id)).execution_status == "CLAIMED"
            run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await ApprovalReconciliationService(db_factory).reconcile_run(
            ctx, row.run_id, checkpoint_exists=False
        )
        release.set()
    assert not obs.call_dispatched
    assert obs.dispatch_fence.lost
    assert resumed.result().status == "NEEDS_ATTENTION"
    async with db_factory() as session:
        action = await session.get(Approval, row.id)
        assert action.execution_status == "UNKNOWN_OUTCOME"
        assert action.dispatch_started_at is None
