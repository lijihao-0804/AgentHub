import asyncio
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select

from packages.agent_runtime.graph.execution_lease import _mark_interrupted, run_execution_lease
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.approvals import ApprovalDecisionStatus, ApprovalExecutionStatus
from packages.control_plane.rbac import RECONCILE_ACTION
from packages.core.execution_context.dispatch import bind_action_claim
from tests.integration.test_approval_reconcile import (
    _read,
    _recover_expired_worker,
    _tool_spec,
    _unknown_outcome,
)
from tests.integration.test_approval_reconcile import (
    db_factory as db_factory,
)
from tests.integration.test_approval_reconcile import (
    migrated_database as migrated_database,
)
from tests.integration.test_approval_reconcile import (
    pytestmark as pytestmark,
)
from tests.integration.test_approval_resume_and_binding_safety import (
    _seed_approval,
    _waiting_approval,
)


async def _declare(svc, context, approval, note="Ledger confirmed no dispatch"):
    return await svc.reconcile(
        context,
        approval.id,
        conclusion=ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED,
        manual=True,
        note=note,
    )


async def _assert_one_failure(factory, base, action, run_id):
    stored, run, tickets, audits = await _read(factory, action.id, run_id, base["workspace_id"])
    assert stored.execution_status == "CONFIRMED_NOT_EXECUTED"
    assert stored.execution_attempt_count == 1 and not tickets
    assert stored.safe_result["reconciliation"]["note"] == "Ledger confirmed no dispatch"
    assert len(audits) == 1
    assert run.status == "FAILED" and run.failure_code == "CONFIRMED_NOT_EXECUTED"
    assert run.execution_owner is None and run.waiting_approval_id is None
    async with factory() as session:
        events = list(
            await session.scalars(
                select(AgentRunEvent).where(
                    AgentRunEvent.agent_run_id == run_id,
                    AgentRunEvent.payload["status"].as_string() == "FAILED",
                )
            )
        )
        assert len(events) == 1 and events[0].event_type == "run.failed"


@asynccontextmanager
async def _leased_claim(db_factory):
    base, gateway = await _seed_approval(db_factory)
    ctx, runtime, waiting, action = await _waiting_approval(db_factory, base, gateway)
    ctx = ctx.model_copy(update={"permissions": ctx.permissions | {RECONCILE_ACTION}})
    svc = runtime.approval_service
    run_id = waiting.run_id
    await svc.decide(ctx, action.id, decision=ApprovalDecisionStatus.APPROVED)
    async with run_execution_lease(
        db_factory, base["workspace_id"], run_id, allowed_statuses={"WAITING_APPROVAL"}
    ) as owner:
        assert owner
        run = await runtime.get_run(ctx, run_id)
        assert run.waiting_approval_id == action.id
        assert await runtime._transition_resume_to_running(run, owner)
        with bind_action_claim(run_id, owner, action.logical_action_id):
            assert await svc.claim_execution(ctx, action.id) is not None
        yield base, ctx, svc, run_id, action, owner


@pytest.mark.asyncio
async def test_replay_across_actual_owner_release(db_factory):
    async with _leased_claim(db_factory) as (base, ctx, svc, run_id, action, owner):
        async with db_factory() as session:
            run = await session.get(AgentRun, run_id, with_for_update=True)
            await _mark_interrupted(session, run, "RUN_EXECUTION_INTERRUPTED")
            await session.commit()
        await _declare(svc, ctx, action)
        await _declare(svc, ctx, action, "duplicate")
        _, run, _, audits = await _read(db_factory, action.id, run_id, base["workspace_id"])
        assert run.status == "NEEDS_ATTENTION" and run.execution_owner == owner
        assert len(audits) == 1
    await asyncio.gather(*(_declare(svc, ctx, action, "retry") for _ in range(2)))
    await _assert_one_failure(db_factory, base, action, run_id)


@pytest.mark.asyncio
async def test_reconcile_historical_lease_reason(db_factory):
    base, ctx, svc, run, action = await _unknown_outcome(db_factory)
    async with db_factory() as session:
        historical = await session.get(AgentRun, run.id)
        historical.failure_code = "RUN_EXECUTION_LEASE_EXPIRED"
        await session.commit()
    await _declare(svc, ctx, action)
    await _declare(svc, ctx, action, "retry")
    await _assert_one_failure(db_factory, base, action, run.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("sibling", [False, True])
async def test_expiry_after_committed_unknown_outcome(db_factory, sibling):
    async with _leased_claim(db_factory) as (base, ctx, svc, run_id, action, owner):
        if sibling:
            other = await svc.create_or_get(
                ctx,
                run_id=run_id,
                agent_version_id=action.agent_version_id,
                tool_revision_id=action.tool_revision_id,
                tool_identity=action.tool_identity,
                arguments=action.canonical_arguments,
                input_schema=_tool_spec()["input_schema"],
                proposal_ordinal=2,
                owner=owner,
            )
            assert other.id != action.id
            await svc.decide(ctx, other.id, decision=ApprovalDecisionStatus.APPROVED)
            with bind_action_claim(run_id, owner, other.logical_action_id):
                assert await svc.claim_execution(ctx, other.id) is not None
        with bind_action_claim(run_id, owner, action.logical_action_id):
            await svc.complete_execution(
                ctx,
                action.id,
                status=ApprovalExecutionStatus.UNKNOWN_OUTCOME,
                failure_code="ACTION_OUTCOME_UNKNOWN",
            )
        # Inject expiry while the lease is held, before normal release can fence it.
        await _recover_expired_worker(db_factory, ctx, run_id)
    await _declare(svc, ctx, action)
    await _declare(svc, ctx, action, "duplicate")
    if sibling:
        _, run, _, audits = await _read(db_factory, action.id, run_id, base["workspace_id"])
        assert run.status == "NEEDS_ATTENTION" and len(audits) == 1
        await _declare(svc, ctx, other)
        await _assert_one_failure(db_factory, base, other, run_id)
    await _assert_one_failure(db_factory, base, action, run_id)
