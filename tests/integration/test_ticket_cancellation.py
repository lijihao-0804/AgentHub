"""PostgreSQL tests for opt-in approval-bound ticket cancellation."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from apps.run_policies import run_policies
from packages.agent_runtime.models import AgentRun
from packages.approvals.contracts import ApprovalDecisionStatus, ApprovalExecutionStatus
from packages.approvals.models import Approval
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.thread_adapter import ThreadProtection
from packages.support.ticket_cancellation import (
    TicketCancellationService,
    VerifiedCancelledIntent,
)
from packages.threads.models import AgentThread
from packages.tools.models import Customer, Ticket
from tests.integration.test_approval_resume_and_binding_safety import (
    _seed_approval,
    _waiting_approval,
)
from tests.integration.test_approval_resume_and_binding_safety import (
    db_factory as db_factory,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as migrated_database,
)

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("created", ["SUCCEEDED", "CONFIRMED_SUCCEEDED"])
async def test_cancel_requires_same_thread_create_and_replays_receipt(db_factory, created):
    base, gateway = await _seed_approval(db_factory)
    context, runtime, waiting, pending = await _waiting_approval(db_factory, base, gateway)
    thread = AgentThread(
        workspace_id=base["workspace_id"],
        agent_id=base["version"].agent_id,
        title="cancellation test",
        created_by=base["user"].id,
    )
    async with db_factory() as session:
        session.add(thread)
        await session.flush()
        run = await session.get(AgentRun, waiting.run_id)
        assert run is not None
        run.thread_id = thread.id
        pending = await session.get(Approval, pending.id)
        assert pending is not None
        customer = await session.scalar(
            select(Customer).where(
                Customer.workspace_id == base["workspace_id"], Customer.customer_ref == "cust"
            )
        )
        assert customer is not None
        pending.tool_identity = "cancel_ticket"
        pending.tool_revision_id = None
        args = {"ticket_ref": "T-CANCEL-1", "reason": "requested cancellation"}
        pending.canonical_arguments = args
        pending.canonical_args_hash = canonical_json_hash(args)
        pending.decision_status = ApprovalDecisionStatus.APPROVED
        pending.execution_status = ApprovalExecutionStatus.CLAIMED
        run.status = "RUNNING"
        run.execution_owner = "cancellation-test"
        run.execution_lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)
        pending.execution_attempt_count = 1
        pending.claimed_at = pending.dispatch_started_at = datetime.now(UTC) - timedelta(seconds=1)
        original_key = f"create-{uuid4().hex}"
        original = Approval(
            workspace_id=base["workspace_id"],
            run_id=run.id,
            agent_version_id=base["version"].id,
            logical_action_id=f"create-logical-{uuid4().hex}",
            tool_revision_id=base["revision"].id,
            tool_identity="create_ticket",
            canonical_arguments={"customer_ref": "cust", "subject": "created in thread"},
            canonical_args_hash="a" * 64,
            requested_by=base["user"].id,
            decision_status=ApprovalDecisionStatus.APPROVED,
            execution_status=created,
            idempotency_key=original_key,
        )
        session.add(original)
        session.add(
            Ticket(
                workspace_id=base["workspace_id"],
                customer_id=customer.id,
                ticket_ref="T-CANCEL-1",
                subject="created in thread",
                status="OPEN",
                idempotency_key=original_key,
            )
        )
        await session.commit()
        current_approval_id = pending.id
        current_key = pending.idempotency_key
        create_key = original.idempotency_key
        thread_id = thread.id
        run_id = run.id
        customer_id = customer.id

    other_run = await runtime.prepare_run(
        context, agent_version_id=base["version"].id, input_text="different thread"
    )
    other_thread = AgentThread(
        workspace_id=base["workspace_id"],
        agent_id=base["version"].agent_id,
        title="other thread",
        created_by=base["user"].id,
    )
    async with db_factory() as session:
        session.add(other_thread)
        await session.flush()
        other_run_row = await session.get(AgentRun, other_run.id)
        original = await session.scalar(
            select(Approval).where(
                Approval.workspace_id == base["workspace_id"],
                Approval.idempotency_key == create_key,
            )
        )
        assert other_run_row is not None and original is not None
        other_run_row.thread_id = other_thread.id
        original.run_id = other_run.id
        await session.commit()

    async with db_factory() as session:
        run = await session.get(AgentRun, run_id)
        assert run is not None
        intent = VerifiedCancelledIntent(
            workspace_id=str(base["workspace_id"]),
            organization_id=str(base["organization_id"]),
            run_id=str(run_id),
            case_id=None,
            thread_id=str(thread_id),
            customer_id=customer_id,
            ticket_ref="T-CANCEL-1",
            server_authored=True,
        )
        cancellation = TicketCancellationService(db_factory)
        definition = type(
            "FrozenBuiltin",
            (),
            {
                "identity": "cancel_ticket",
                "effect": type("Effect", (), {"value": "WRITE"})(),
                "source_kind": type("Source", (), {"value": "BUILTIN"})(),
                "revision_id": None,
                "input_schema": {
                    "type": "object",
                    "properties": {"ticket_ref": {"type": "string"}, "reason": {"type": "string"}},
                    "required": ["ticket_ref", "reason"],
                    "additionalProperties": False,
                },
            },
        )()
        with pytest.raises(ValueError, match="CANCEL_ORIGINAL_CREATE_UNVERIFIED"):
            await cancellation.cancel(
                context=context,
                run=run,
                current_approval_id=current_approval_id,
                intent=intent,
                arguments=args,
                idempotency_key=current_key,
                definition=definition,
            )
        original = await session.scalar(
            select(Approval).where(
                Approval.workspace_id == base["workspace_id"],
                Approval.idempotency_key == create_key,
            )
        )
        assert original is not None
        original.run_id = run_id
        await session.commit()
        with pytest.raises(ValueError, match="CANCEL_TICKET_NOT_OWNED"):
            await cancellation.cancel(
                context=context, run=run, current_approval_id=current_approval_id,
                intent=replace(intent, customer_id=uuid4()), arguments=args,
                idempotency_key=current_key, definition=definition,
            )
        with pytest.raises(ValueError, match="CANCEL_APPROVAL_ARGUMENTS_MISMATCH"):
            await cancellation.cancel(
                context=context,
                run=run,
                current_approval_id=current_approval_id,
                intent=intent,
                arguments={**args, "reason": "altered"},
                idempotency_key=current_key,
                definition=definition,
            )
        await session.execute(
            update(Ticket)
            .where(
                Ticket.workspace_id == base["workspace_id"],
                Ticket.ticket_ref == "T-CANCEL-1",
            )
            .values(status="PENDING")
        )
        await session.commit()
        with pytest.raises(ValueError, match="CANCEL_TICKET_NOT_OPEN"):
            await cancellation.cancel(
                context=context,
                run=run,
                current_approval_id=current_approval_id,
                intent=intent,
                arguments=args,
                idempotency_key=current_key,
                definition=definition,
            )
        await session.execute(
            update(Ticket)
            .where(
                Ticket.workspace_id == base["workspace_id"],
                Ticket.ticket_ref == "T-CANCEL-1",
            )
            .values(status="OPEN")
        )
        await session.commit()
        first = await cancellation.cancel(
            context=context,
            run=run,
            current_approval_id=current_approval_id,
            intent=intent,
            arguments=args,
            idempotency_key=current_key,
            definition=definition,
        )
        completed = await session.get(Approval, current_approval_id, populate_existing=True)
        assert completed.execution_status == ApprovalExecutionStatus.SUCCEEDED
        assert completed.executed_at is not None and completed.safe_result == first
        replay = await cancellation.cancel(
            context=context,
            run=run,
            current_approval_id=current_approval_id,
            intent=intent,
            arguments=args,
            idempotency_key=current_key,
            definition=definition,
        )
        assert first == replay
        assert replay["status"] == "CANCELLED"
        stored = await session.scalar(
            select(Ticket).where(
                Ticket.workspace_id == base["workspace_id"], Ticket.ticket_ref == "T-CANCEL-1"
            )
        )
        assert stored is not None
        assert stored.status == "CANCELLED" and stored.version == 2


@pytest.mark.asyncio
async def test_untrusted_cancel_intent_is_rejected():
    from packages.support.ticket_cancellation import verify_intent

    context = type(
        "Context",
        (),
        {"workspace_id": "w", "organization": type("Org", (), {"organization_id": "o"})()},
    )()
    run = type("Run", (), {"id": "r", "thread_id": "t"})()
    thread = type("Thread", (), {"id": "t"})()
    permit = VerifiedCancelledIntent("w", "o", "r", None, "t", uuid4(), "T-1", False)
    with pytest.raises(ValueError, match="SCOPE_INVALID"):
        verify_intent(permit, context, run, thread, None)


@pytest.mark.asyncio
async def test_governed_saga_creates_cancels_then_accepts_an_explicit_new_intent(db_factory):
    from unittest.mock import AsyncMock

    from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
    from packages.agent_runtime.models import AgentVersion, Tool, ToolRevision
    from packages.agent_runtime.runtime import AgentRunService
    from packages.approvals import ApprovalService
    from packages.control_plane.product_control_plane import BuiltinToolCatalog
    from packages.model_gateway.contracts import ModelResponse, ModelToolCall
    from packages.threads.service import ThreadService
    from packages.tools.actions import ActionRuntime, CancelTicketActionExecutor
    from tests.integration.test_m4c_agent_runtime import ScriptedGateway

    base, _ = await _seed_approval(db_factory)
    workspace = base["workspace_id"]
    version_id = base["version"].id
    context = base["context"].model_copy(
        update={
            "permissions": frozenset({"agent_run", "workspace_read", "tool_run", "approve_action"}),
        }
    )
    async with db_factory() as session:
        spec = BuiltinToolCatalog.spec("cancel_ticket")
        tool = Tool(workspace_id=workspace, name="cancel_ticket", enabled=True)
        session.add(tool)
        await session.flush()
        revision = ToolRevision(
            workspace_id=workspace,
            tool_id=tool.id,
            revision_number=1,
            spec=spec,
            spec_hash=canonical_json_hash(spec),
            created_by=base["user"].id,
        )
        session.add(revision)
        await session.flush()
        version = await session.get(AgentVersion, version_id)
        snapshot = {
            **version.resolved_spec,
            "tools": [
                *version.resolved_spec["tools"],
                {
                    "tool_revision_id": str(revision.id),
                    "tool_spec_hash": revision.spec_hash,
                    "effect": "WRITE",
                    "risk_level": "HIGH",
                    "approval_policy": "ALWAYS",
                },
            ],
        }
        version.resolved_spec = snapshot
        version.resolved_spec_hash = canonical_json_hash(snapshot)
        customer = await session.scalar(select(Customer).where(Customer.workspace_id == workspace))
        customer_id = customer.id
        await session.commit()
    threads = ThreadService(db_factory, thread_protection=ThreadProtection())
    thread = await threads.create_thread(
        context, agent_id=base["version"].agent_id, title="Governed Saga"
    )
    approvals = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    cancellation = TicketCancellationService(db_factory)
    cancel = cancellation.cancel
    cancellation.cancel = AsyncMock(wraps=cancel)
    cancellation_target = None

    def intent_provider(scope, run, verified_thread):
        if run.input_text not in {"cancel the previous issue", "do not reopen the previous issue"}:
            return None
        return VerifiedCancelledIntent(
            scope.workspace_id,
            scope.organization.organization_id,
            str(run.id),
            None,
            str(verified_thread.id),
            customer_id,
            cancellation_target,
            True,
        )

    async def submit(text, tool, arguments, *, approval_expected=True, change_target=False):
        gateway = ScriptedGateway(
            [
                ModelResponse(
                    "",
                    "fake",
                    "fake-approval",
                    tool_calls=(ModelToolCall(tool, arguments, f"call-{uuid4().hex}"),),
                ),
                ModelResponse("Done.", "fake", "fake-approval"),
            ]
        )
        runtime = AgentRunService(
            db_factory,
            model_gateway_factory=lambda _: gateway,
            approval_service=approvals,
            checkpoint_adapter=LangGraphCheckpointAdapter(TEST_DATABASE_URL),
            action_runtime=ActionRuntime(
                session_factory=db_factory,
                cancel_ticket_executor=CancelTicketActionExecutor(db_factory, cancellation),
            ),
            cancelled_intent_provider=intent_provider,
            **run_policies(),
        )
        turn = await threads.open_turn(
            context, thread.id, user_input=text, agent_version_id=version_id
        )
        outcome = await runtime.run(
            context,
            agent_version_id=version_id,
            input_text=text,
            thread_id=thread.id,
            thread_turn_id=turn.id,
        )
        async with db_factory() as session:
            approvals_for_run = list(
                await session.scalars(
                    select(Approval).where(
                        Approval.workspace_id == workspace,
                        Approval.run_id == outcome.run_id,
                    )
                )
            )
        if not approval_expected:
            assert outcome.status == "SUCCEEDED", outcome.failure_code
            assert not approvals_for_run
            return
        assert outcome.status == "WAITING_APPROVAL", outcome.failure_code
        assert len(approvals_for_run) == 1
        approval = approvals_for_run[0]
        if tool == "cancel_ticket":
            assert approval.decision_status == ApprovalDecisionStatus.PENDING
            assert approval.execution_status == ApprovalExecutionStatus.NOT_STARTED
            cancellation.cancel.assert_not_awaited()
        await approvals.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
        if change_target:
            # Resume replays the policy node. Change the server target only once
            # the claim is durable, so this exercises the dispatch-time check.
            async def changed_after_claim(*args):
                async with db_factory() as session:
                    current = await session.get(Approval, approval.id)
                intent = intent_provider(*args)
                if current.execution_status == ApprovalExecutionStatus.CLAIMED:
                    return replace(intent, ticket_ref="T-UNAPPROVED")
                return intent

            runtime.cancelled_intent_provider = changed_after_claim
        finished = await runtime.resume(context, run_id=outcome.run_id, approval_id=approval.id)
        assert finished.status == "SUCCEEDED", finished.failure_code
        async with db_factory() as session:
            stored = await session.get(Approval, approval.id)
            if change_target:
                assert stored.decision_source == "HUMAN"
                assert stored.decision_status == ApprovalDecisionStatus.APPROVED
                assert stored.execution_status == ApprovalExecutionStatus.FAILED
                assert stored.failure_code == "CANCEL_INTENT_NOT_VERIFIED"
                assert stored.dispatch_started_at is None
                cancellation.cancel.assert_not_awaited()
                return
            assert stored.execution_status == ApprovalExecutionStatus.SUCCEEDED, stored.failure_code

    await submit(
        "create the first issue", "create_ticket", {"customer_ref": "cust", "subject": "Fan"}
    )
    async with db_factory() as session:
        ticket = await session.scalar(select(Ticket).where(Ticket.workspace_id == workspace))
        cancellation_target = ticket.ticket_ref
    await submit(
        "cancel the previous issue",
        "cancel_ticket",
        {"ticket_ref": cancellation_target, "reason": "Changed after approval"},
        change_target=True,
    )
    await submit(
        "cancel the previous issue",
        "cancel_ticket",
        {
            "ticket_ref": cancellation_target,
            "reason": "Customer cancelled this issue",
        },
    )
    cancellation.cancel.assert_awaited_once()
    approved = cancellation.cancel.await_args.kwargs
    other_principal = context.organization.principal.model_copy(update={"user_id": str(uuid4())})
    other_org = context.organization.model_copy(update={"principal": other_principal})
    foreign = context.model_copy(update={"organization": other_org})
    with pytest.raises(ValueError, match="CANCEL_APPROVAL_SCOPE_INVALID"):
        await cancel(**{**approved, "context": foreign})
    await submit(
        "do not reopen the previous issue",
        "create_ticket",
        {
            "customer_ref": "cust",
            "subject": "A paraphrase of the first issue",
        },
        approval_expected=False,
    )
    await submit(
        "create a separate issue",
        "create_ticket",
        {
            "customer_ref": "cust",
            "subject": "Display",
        },
    )
    async with db_factory() as session:
        tickets = list(
            await session.scalars(select(Ticket).where(Ticket.workspace_id == workspace))
        )
    assert {(ticket.subject, ticket.status) for ticket in tickets} == {
        ("Fan", "CANCELLED"),
        ("Display", "OPEN"),
    }
