"""RT-06 and RT-04 against isolated PostgreSQL and real LangGraph checkpoints."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from packages.agent_runtime.adapters.langgraph import PostgresCheckpointProbe, interrupt_payloads
from packages.agent_runtime.graph.execution_lease import run_execution_lease
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.run_transitions import owns_execution
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.approvals import Approval, ApprovalDecisionStatus, ApprovalExecutionStatus
from packages.approvals.reconciliation import ApprovalReconciliationService
from packages.core.config.settings import Settings
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.tools.models import Customer, Ticket
from tests.integration.test_approval_reconcile import _add_workspace_member, _workspace_context
from tests.integration.test_approval_resume_and_binding_safety import _service, _tool_spec
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (
    ScriptedApprovalGateway,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as db_factory,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as migrated_database,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("AGENTHUB_TEST_DATABASE_URL"), reason="isolated PostgreSQL required"
    ),
]
YES = ApprovalDecisionStatus.APPROVED


@asynccontextmanager
async def _gap_graph(service, ctx, run):
    factory = service.session_factory
    async with run_execution_lease(
        factory, run.workspace_id, run.id, allowed_statuses={"RUNNING"}
    ) as owner:
        assert owner
        yield _AgentRunGraph(service, ctx, run, execution_owner_token=owner)
        # Leave the pre-pointer snapshot for the selected recovery path. Normal
        # lease exit on a still-owned RUNNING row would mark it interrupted.
        async with factory.begin() as session:
            current = await session.get(AgentRun, run.id, with_for_update=True)
            assert current is not None and owns_execution(current, owner, datetime.now(UTC))
            assert current.status == "RUNNING" and current.waiting_approval_id is None
            current.execution_owner = None
            current.execution_lease_expires_at = None


async def _round(factory, *, dual=False, wall=None, gap=False, before_interrupt=False):
    async with factory() as session:
        base = await _seed(
            session,
            label=uuid4().hex,
            tool_spec=_tool_spec(),
            model="fake-approval",
            runtime={"max_wall_seconds": wall} if wall else {},
        )
        session.add(
            Customer(workspace_id=base["workspace_id"], customer_ref="cust", name="Synthetic")
        )
        await session.commit()
    ctx = await _workspace_context(factory, base["user"].id, base["workspace_id"])
    gateway = ScriptedApprovalGateway()
    gateway.responses[0] = ModelResponse(
        content="",
        provider="fake",
        model="fake-approval",
        tool_calls=tuple(
            ModelToolCall(
                name="create_ticket",
                arguments={"customer_ref": "cust", "subject": f"ticket-{i}"},
                provider_tool_call_id=f"provider-{i}",
            )
            for i in range(2)
        ),
    )
    service = _service(factory, gateway)
    service.approval_service.settings = Settings(testing=True, approval_dual_high_risk=dual)
    run = await service.prepare_run(
        ctx, agent_version_id=base["version"].id, input_text="two tickets"
    )
    if gap:
        # Stop at the real checkpoint commit, before _waiting_result commits the Run pointer.
        async with _gap_graph(service, ctx, run) as graph:
            initial = service._initial_state(run, run.agent_version_id)
            if before_interrupt:

                def crash(_payload):
                    raise RuntimeError("synthetic pre-interrupt crash")

                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr("packages.agent_runtime.runtime_graph.approval_interrupt", crash)
                    with pytest.raises(RuntimeError, match="synthetic pre-interrupt crash"):
                        await service._invoke_graph(graph, initial, run)
            else:
                state = await service._invoke_graph(graph, initial, run)
                (payload,) = interrupt_payloads(state)
                assert len(payload["approval_batch"]) == 2
    else:
        result = await service.execute_prepared_run(ctx, run_id=run.id)
        assert result.status == "WAITING_APPROVAL", result.failure_code
    approvals = service.approval_service
    rows = sorted(
        await approvals.list_for_run(ctx, run.id), key=lambda a: a.canonical_arguments["subject"]
    )
    assert len(rows) == 2 and rows[0].proposal_round == rows[1].proposal_round
    return SimpleNamespace(
        factory=factory,
        base=base,
        ctx=ctx,
        service=service,
        approvals=approvals,
        gateway=gateway,
        run_id=run.id,
        ids=[row.id for row in rows],
    )


async def _load(case):
    async with case.factory() as session:
        run = await session.get(AgentRun, case.run_id)
        actions = [await session.get(Approval, key) for key in case.ids]
        tickets = list(
            await session.scalars(select(Ticket).where(Ticket.workspace_id == run.workspace_id))
        )
        return run, actions, tickets


async def _approve(case):
    _, active, _ = await case.approvals.decide_batch(case.ctx, case.ids, decision=YES)
    assert active == case.ids[0]


async def _restart(case, index=0):
    service = _service(case.factory, case.gateway)
    return await service.resume(case.ctx, run_id=case.run_id, approval_id=case.ids[index])


async def test_parallel_quorum_and_multiple_approved_writes(db_factory):
    case = await _round(db_factory, dual=True)

    async def voter():
        user = await _add_workspace_member(db_factory, case.base, "APPROVER")
        return await _workspace_context(db_factory, user.id, case.base["workspace_id"])

    first, second = await asyncio.gather(voter(), voter())

    async def submit(actor, reverse=False):
        return await case.approvals.decide_batch(
            actor, case.ids[::-1] if reverse else case.ids, decision=YES
        )

    duplicates = await asyncio.gather(submit(first), submit(first, True))
    assert all(active is None for _, active, _ in duplicates)
    run, rows, tickets = await _load(case)
    assert not run.resume_pending and not tickets
    assert all(
        row.required_approvals == 2
        and str(row.first_approved_by) == first.user_id
        and row.decision_status == "PENDING"
        for row in rows
    )
    assert (await _restart(case)).status == "WAITING_APPROVAL"
    _, active, _ = await submit(second, True)
    assert active == case.ids[0]
    # Lose the HTTP response after commit. A fresh service must use the frozen quorum.
    run, rows, _ = await _load(case)
    assert run.resume_pending and all(str(row.decided_by) == second.user_id for row in rows)
    assert (await _restart(case)).status == "SUCCEEDED"
    assert (await _restart(case)).status == "SUCCEEDED"
    run, rows, tickets = await _load(case)
    assert not run.resume_pending and run.waiting_approval_id is None
    assert len(tickets) == 2
    assert {t.idempotency_key for t in tickets} == {row.logical_action_id for row in rows}
    assert all(
        row.execution_status == "SUCCEEDED" and row.execution_attempt_count == 1 for row in rows
    )


async def test_checkpoint_commit_before_wait_pointer_reentry(db_factory):
    case = await _round(db_factory, gap=True)
    reconciler = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(case.service.checkpoint_adapter)
    )
    run = await reconciler.reconcile_run(case.ctx, case.run_id)
    assert run.status == "WAITING_APPROVAL" and run.waiting_approval_id == case.ids[0]
    await _approve(case)
    assert (await _restart(case)).status == "SUCCEEDED"
    assert len((await _load(case))[2]) == 2


async def test_partial_checkpoint_reentry(db_factory):
    case = await _round(db_factory)
    await case.approvals.decide(case.ctx, case.ids[0], decision=YES)
    assert (await _restart(case)).status == "WAITING_APPROVAL"
    run, rows, tickets = await _load(case)
    assert run.waiting_approval_id == case.ids[1] and not run.resume_pending
    assert not tickets and all(row.execution_status == "NOT_STARTED" for row in rows)
    await case.approvals.decide(case.ctx, case.ids[1], decision=ApprovalDecisionStatus.DENIED)
    assert (await _restart(case, 1)).status == "SUCCEEDED"
    _, rows, tickets = await _load(case)
    assert len(tickets) == 1 and tickets[0].idempotency_key == rows[0].logical_action_id
    assert rows[1].execution_status == "NOT_STARTED"


@pytest.mark.parametrize("prior", [0, 1])
async def test_prior_unknown_fences_remaining_write(db_factory, prior):
    case = await _round(db_factory)
    await _approve(case)
    assert await case.approvals.claim_execution(case.ctx, case.ids[prior])
    await case.approvals.complete_execution(
        case.ctx, case.ids[prior], status=ApprovalExecutionStatus.UNKNOWN_OUTCOME
    )
    result = await _restart(case)
    assert (
        result.status == "NEEDS_ATTENTION"
        and result.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    )
    assert (await _restart(case)).status == "NEEDS_ATTENTION"
    _, rows, tickets = await _load(case)
    assert not tickets
    assert rows[prior].execution_status == "UNKNOWN_OUTCOME"
    assert rows[prior].execution_attempt_count == 1
    assert rows[1 - prior].execution_status == "NOT_STARTED"
    assert rows[1 - prior].execution_attempt_count == 0
    assert await case.approvals.claim_execution(case.ctx, case.ids[1 - prior]) is None


async def test_wall_timeout_after_committed_dispatch(db_factory):
    case = await _round(db_factory, wall=6)
    await _approve(case)
    execute = case.service.action_runtime.execute
    dispatched = []

    async def lost_response(*args, **kwargs):
        result = await execute(*args, **kwargs)
        assert result.status.value == "SUCCEEDED"
        dispatched.append(kwargs["idempotency_key"])
        await asyncio.Event().wait()

    case.service.action_runtime.execute = lost_response
    async with asyncio.timeout(16):
        result = await case.service.resume(case.ctx, run_id=case.run_id, approval_id=case.ids[0])
    assert (
        result.status == "NEEDS_ATTENTION"
        and result.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    )
    assert (await _restart(case)).status == "NEEDS_ATTENTION"
    run, rows, tickets = await _load(case)
    assert dispatched == [rows[0].logical_action_id]
    assert len(tickets) == 1 and tickets[0].idempotency_key == dispatched[0]
    assert [row.execution_status for row in rows] == ["UNKNOWN_OUTCOME", "NOT_STARTED"]
    assert not run.resume_pending and run.execution_owner is None


async def test_two_concurrent_voters_only_one_resume(db_factory):
    case = await _round(db_factory, dual=True)
    voters = []
    for _ in range(2):
        user = await _add_workspace_member(db_factory, case.base, "APPROVER")
        voters.append(await _workspace_context(db_factory, user.id, case.base["workspace_id"]))
    ready = asyncio.Barrier(2)

    async def vote(actor, ids):
        await ready.wait()
        return await case.approvals.decide_batch(actor, ids, decision=YES)

    async with asyncio.timeout(10):
        results = await asyncio.gather(vote(voters[0], case.ids), vote(voters[1], case.ids[::-1]))
    assert {active for _, active, _ in results} == {None, case.ids[0]}
    run, rows, tickets = await _load(case)
    assert run.resume_pending and not tickets
    assert all(
        row.decision_status == "APPROVED" and row.execution_status == "NOT_STARTED" for row in rows
    )
    assert all(
        {str(row.first_approved_by), str(row.decided_by)} == {v.user_id for v in voters}
        for row in rows
    )


async def test_action_commit_before_checkpoint_reentry(db_factory):
    from packages.tools.runtime import PublishedToolResolver
    from tests.integration.test_m5a_approval_runtime import _commit_write_before_checkpoint

    case = await _round(db_factory)
    await _approve(case)
    approval = await case.approvals.get(case.ctx, case.ids[0])
    async with db_factory() as session:
        definition = await PublishedToolResolver(session).resolve(
            workspace_id=approval.workspace_id,
            agent_version_id=approval.agent_version_id,
            tool_identity=approval.tool_identity,
        )
    await _commit_write_before_checkpoint(case.service, case.ctx, approval, definition)
    assert (await _restart(case)).status == "SUCCEEDED"
    _, rows, tickets = await _load(case)
    assert len(tickets) == 2 and all(row.execution_attempt_count == 1 for row in rows)
    assert {t.idempotency_key for t in tickets} == {row.idempotency_key for row in rows}


async def test_worker_recovers_decided_anchor_with_other_pending(db_factory):
    case = await _round(db_factory, gap=True)
    await case.approvals.decide(case.ctx, case.ids[0], decision=YES)
    dispatched = []

    async def dispatch(run, row):
        if run.id == case.run_id:
            dispatched.append(row.id)

    worker = ApprovalReconciliationService(
        db_factory,
        checkpoint_probe=PostgresCheckpointProbe(case.service.checkpoint_adapter),
        resume_dispatch=dispatch,
    )
    stats = await worker.reconcile_candidates(stale_after_seconds=0, batch_size=100)
    assert stats["errors"] == 0 and dispatched == [case.ids[0]]
    assert (await _restart(case)).status == "WAITING_APPROVAL"
    run, _, tickets = await _load(case)
    assert run.waiting_approval_id == case.ids[1] and not tickets


@pytest.mark.parametrize("reenter", [False, True])
async def test_approval_commit_before_interrupt(db_factory, reenter):
    case = await _round(db_factory, gap=True, before_interrupt=True)
    service = _service(db_factory, case.gateway)
    if reenter:
        # Replay just the interrupted node from the prior durable graph checkpoint.
        run, _, _ = await _load(case)
        async with _gap_graph(service, case.ctx, run) as graph:
            state = await service._invoke_graph(graph, None, run)
        (payload,) = interrupt_payloads(state)
        assert [item["approval_id"] for item in payload["approval_batch"]] == list(
            map(str, case.ids)
        )
        assert len(await case.approvals.list_for_run(case.ctx, run.id)) == 2
        assert case.gateway.calls == 1
    reconciler = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(service.checkpoint_adapter)
    )
    run = await reconciler.reconcile_run(case.ctx, case.run_id)
    if reenter:
        assert run.status == "WAITING_APPROVAL" and run.waiting_approval_id == case.ids[0]
        await _approve(case)
        assert (await _restart(case)).status == "SUCCEEDED"
        assert len((await _load(case))[2]) == 2
    else:
        assert run.status == "NEEDS_ATTENTION" and run.failure_code == "APPROVAL_CHECKPOINT_INVALID"
        assert not run.resume_pending and not (await _load(case))[2]


async def test_unknown_with_pending_sibling_blocks_worker_resume(db_factory):
    case = await _round(db_factory)
    await case.approvals.decide(case.ctx, case.ids[0], decision=YES)
    assert await case.approvals.claim_execution(case.ctx, case.ids[0])
    await case.approvals.complete_execution(
        case.ctx, case.ids[0], status=ApprovalExecutionStatus.UNKNOWN_OUTCOME
    )
    reconciler = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(case.service.checkpoint_adapter)
    )
    run = await reconciler.reconcile_run(case.ctx, case.run_id)
    assert run.status == "NEEDS_ATTENTION" and run.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert not run.resume_pending
    _, rows, tickets = await _load(case)
    assert not tickets and rows[1].decision_status == "PENDING"
    assert rows[1].execution_status == "NOT_STARTED"


async def test_wait_pointer_disagrees_with_checkpoint(db_factory):
    case = await _round(db_factory)
    await _approve(case)
    async with db_factory.begin() as session:
        run = await session.get(AgentRun, case.run_id)
        run.waiting_approval_id = case.ids[1]
    worker = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(case.service.checkpoint_adapter)
    )
    run = await worker.reconcile_run(case.ctx, case.run_id)
    assert run.status == "NEEDS_ATTENTION" and not run.resume_pending
    assert run.failure_code == "APPROVAL_CHECKPOINT_INVALID"


async def test_deadline_after_claim_before_dispatch(db_factory, monkeypatch):
    case = await _round(db_factory, wall=6)
    await _approve(case)
    claim = case.approvals.claim_execution
    claimed = []

    async def remember(*args):
        row = await claim(*args)
        claimed.append(row.id)
        return row

    original = case.service._authoritative_run_context

    async def stalled(*args):
        if claimed:
            await asyncio.Event().wait()
        return await original(*args)

    monkeypatch.setattr(case.approvals, "claim_execution", remember)
    monkeypatch.setattr(type(case.service), "_authoritative_run_context", lambda _, *a: stalled(*a))
    async with asyncio.timeout(16):
        await case.service.resume(case.ctx, run_id=case.run_id, approval_id=case.ids[0])
    run, rows, tickets = await _load(case)
    assert claimed == [case.ids[0]] and not tickets
    assert [row.execution_status for row in rows] == ["FAILED", "NOT_STARTED"]
    assert run.status == "FAILED" and run.failure_code == "AGENT_WALL_TIMEOUT"


async def test_reconcile_ignores_probe_superseded_by_partial_resume(db_factory, monkeypatch):
    from packages.approvals import reconciliation

    case = await _round(db_factory)
    await case.approvals.decide(case.ctx, case.ids[0], decision=YES)
    probe = reconciliation._probe_approval_checkpoint

    async def resume_after_read(*args):
        snapshot = await probe(*args)
        assert (await _restart(case)).status == "WAITING_APPROVAL"
        return snapshot

    monkeypatch.setattr(reconciliation, "_probe_approval_checkpoint", resume_after_read)
    worker = ApprovalReconciliationService(
        db_factory, checkpoint_probe=PostgresCheckpointProbe(case.service.checkpoint_adapter)
    )
    run = await worker.reconcile_run(case.ctx, case.run_id)
    assert run.status == "WAITING_APPROVAL" and not run.resume_pending
    assert run.waiting_approval_id == case.ids[1]
