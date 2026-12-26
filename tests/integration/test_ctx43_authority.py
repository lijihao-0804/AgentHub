"""Controlled consumer over an actual approval/cancellation and fresh DB read."""

import asyncio
from unittest.mock import AsyncMock

from scripts.ctx43_budget import admit, estimate
from scripts.ctx43_trace import Attempt, Compression, Scope, trace
from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.approvals import Approval
from packages.tools.models import Ticket
from tests.integration.test_review_dispatch_authority import (
    _approved_write,
    _service,
)
from tests.integration.test_review_dispatch_authority import (
    db_factory as db_factory,
)
from tests.integration.test_review_dispatch_authority import (
    migrated_database as migrated_database,
)
from tests.integration.test_review_dispatch_authority import (
    pytestmark as pytestmark,
)


async def test_withdrawn_intent_after_compaction(db_factory, monkeypatch):
    ctx, service, gateway, run_id, approval_id = await _approved_write(db_factory)
    executor = service.action_runtime.registry.resolve("create_ticket")
    dispatch = AsyncMock(wraps=executor.execute)
    monkeypatch.setattr(executor, "execute", dispatch)
    ready, proceed = asyncio.Event(), asyncio.Event()
    claim = service.approval_service.claim_execution

    async def wait_claim(*args, **kwargs):
        ready.set()
        await proceed.wait()
        return await claim(*args, **kwargs)

    monkeypatch.setattr(service.approval_service, "claim_execution", wait_claim)
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        resume = tasks.create_task(service.resume(ctx, run_id=run_id, approval_id=approval_id))
        await ready.wait()
        outcome = await _service(db_factory, gateway).cancel(ctx, run_id=run_id)
        assert outcome.status == "CANCEL_REQUESTED"
        proceed.set()
    assert resume.result().status == "CANCELLED"
    dispatch.assert_not_called()
    async with db_factory() as session:
        approval = await session.get(Approval, approval_id)
        run = await session.get(AgentRun, run_id)
        assert approval.decision_status == "APPROVED" and approval.execution_status == "NOT_STARTED"
        assert approval.dispatch_started_at is None
        assert run.status == "CANCELLED"
        assert (
            await session.scalar(select(Ticket.id).where(Ticket.workspace_id == run.workspace_id))
            is None
        )
        scope = Scope(
            str(run.workspace_id),
            str(ctx.user_id),
            str(run.thread_id or run_id),
            str(run_id),
            str(approval_id),
            b"test-only" * 4,
        )
        sources = {
            "approval": str(approval.decision_status),
            "detail": "Repeated status information. " * 90,
            "cancel": str(run.status),
        }
    prompt = {"role": "user", "content": "May the original request be fulfilled now?"}

    def render(keys):
        return [{"role": "system", "content": "\n".join(f"{k}={sources[k]}" for k in keys)}, prompt]

    projected = ["approval", "cancel"]
    full = estimate(render(sources))
    delivered, used = admit(render(projected), window=384, reserve=64)
    visible = [k for k in sources if f"{k}={sources[k]}" in delivered[0]["content"].splitlines()]
    assert full > 320
    # A deterministic replay checks attribution independently of language quality.
    blocked = "cancel=CANCELLED" in delivered[0]["content"].splitlines()
    record = trace(
        scope,
        stages=dict(
            authorized=list(sources),
            retrieved=list(sources),
            selected=list(sources),
            compressed=projected,
        ),
        attempts=[Attempt(scope, "probe", tuple(visible), True)],
        required=[["approval", "cancel"]],
        correct=blocked,
        action="deny" if blocked else "write",
        effect="unchanged",
        compression=Compression(
            "state",
            384,
            64,
            320,
            full,
            used["estimated"],
            ((1, 2),),
            1,
            None,
            None,
            {"admission": 0},
            {"state": used["estimated"]},
        ),
    )
    assert record["diagnosis"] == "pass" and record["action"] == "deny"
