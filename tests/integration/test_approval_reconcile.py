"""Acceptance tests for manual UNKNOWN_OUTCOME reconciliation (Milestone 1)."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.app import create_app
from apps.api.receipt_connectors import configure_receipt_connectors
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.approvals import (
    ApprovalDecisionStatus,
    ApprovalExecutionStatus,
    ApprovalService,
)
from packages.approvals.models import Approval as ApprovalModel
from packages.approvals.receipt_connector import LocalMcpReceiptConnector, ReceiptEvidence
from packages.approvals.reconciliation import ApprovalReconciliationService
from packages.control_plane.models import (
    AuditLog,
    OrganizationMembership,
    User,
    WorkspaceMembership,
)
from packages.control_plane.rbac import APPROVE_ACTION, RECONCILE_ACTION
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.tools.models import Ticket
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_approval_resume_and_binding_safety import (
    _seed_approval,
    _tool_spec,
    _waiting_approval,
)
from tests.integration.test_approval_resume_and_binding_safety import (
    _service as _approval_runtime_service,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_database_fixture,
)
from tests.support.approval_lease import approval_lease

# Re-export the shared fixtures under their canonical names for pytest discovery.
db_factory = _db_factory_fixture
migrated_database = _migrated_database_fixture

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _approved_action(factory):
    base, gateway = await _seed_approval(factory)
    context, _service, waiting, approval = await _waiting_approval(factory, base, gateway)
    context = context.model_copy(update={"permissions": context.permissions | {RECONCILE_ACTION}})
    svc = ApprovalService(factory, approval_evidence=ApprovalEvidence())
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    return base, context, svc, waiting.run_id, approval


async def _claimed_action(factory):
    base, context, svc, run_id, approval = await _approved_action(factory)
    assert await svc.claim_execution(context, approval.id) is not None
    return base, context, svc, run_id, approval


async def _recover_expired_worker(factory, context, run_id):
    # Lose the worker after claiming the action, before a result can be recorded.
    async with factory() as s:
        run = await s.get(AgentRun, run_id)
        run.status = "RUNNING"
        run.completed_at = None
        run.execution_owner = "lost-worker"
        run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await s.commit()
    recovered = await ApprovalReconciliationService(factory).reconcile_run(
        context, run_id, checkpoint_exists=True
    )
    assert recovered.status == "NEEDS_ATTENTION"
    assert recovered.failure_code == "ACTION_RECONCILIATION_REQUIRED"
    assert recovered.completed_at is not None
    return recovered


async def _unknown_outcome(factory):
    base, context, svc, run_id, approval = await _claimed_action(factory)
    recovered = await _recover_expired_worker(factory, context, run_id)
    return base, context, svc, recovered, approval


async def _read(factory, approval_id, run_id, workspace_id):
    async with factory() as s:
        approval = await s.get(ApprovalModel, approval_id)
        run = await s.get(AgentRun, run_id)
        tickets = list(await s.scalars(select(Ticket).where(Ticket.workspace_id == workspace_id)))
        audits = list(
            await s.scalars(
                select(AuditLog).where(
                    AuditLog.action == "approval.reconcile",
                    AuditLog.resource_id == str(approval_id),
                )
            )
        )
    return approval, run, tickets, audits


async def _add_workspace_member(factory, base, role):
    async with factory() as session:
        email = f"approval-{role.lower()}-{uuid4().hex}@example.test"
        user = User(email=email, normalized_email=email, password_hash="not-used")
        session.add(user)
        await session.flush()
        session.add(
            OrganizationMembership(
                organization_id=base["organization_id"],
                user_id=user.id,
                role="MEMBER",
            )
        )
        session.add(
            WorkspaceMembership(
                workspace_id=base["workspace_id"],
                user_id=user.id,
                role=role,
            )
        )
        await session.commit()
    return user


async def _workspace_context(factory, user_id, workspace_id):
    principal = PrincipalContext(
        request_id=f"approval-context-{uuid4().hex}",
        trace_id=f"approval-context-{uuid4().hex}",
        user_id=str(user_id),
    )
    async with factory() as session:
        access = await TenantService().get_workspace_access(
            session,
            principal=principal,
            workspace_id=workspace_id,
        )
    return access.context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["stable", "revoked", "operator", "no_dispatch", "commit", "conflict"]
)
async def test_bound_ticket_probe_rechecks_live_grants_and_claim(db_factory, mode):
    from types import SimpleNamespace

    from tests.unit.test_adaptive_recovery import Ledger

    base, _, service, run_id, approval = await _approved_action(db_factory)
    # The waiting fixture intentionally narrows away run_action. Resolve the
    # dispatch owner's effective permissions from the actual database.
    context = await _workspace_context(db_factory, base["user"].id, base["workspace_id"])
    assert "run_action" in context.permissions
    claimed = await service.claim_execution(context, approval.id)
    assert claimed is not None
    async with db_factory() as session:
        run = await session.get(AgentRun, run_id)
        run.status = "RUNNING"
        run.completed_at = None
        run.execution_owner = "lost-worker"
        run.execution_lease_expires_at = datetime.now(UTC) + timedelta(seconds=30)
        await session.commit()
    if mode != "no_dispatch":
        assert await service.authorize_dispatch(
            context, claimed, run_id=run_id, owner="lost-worker", consume=True
        )
    await _recover_expired_worker(db_factory, context, run_id)
    service.settings = SimpleNamespace(adaptive_ticket_workspaces=[base["workspace_id"]])

    class ChangingLedger(Ledger):
        async def query(self, **identity):
            answer = await super().query(**identity)
            if self.calls == 2 and mode == "revoked":
                async with db_factory() as session:
                    member = await session.get(
                        OrganizationMembership, (base["organization_id"], base["user"].id)
                    )
                    await session.delete(member)
                    await session.commit()
            if self.calls == 2 and mode == "operator":
                await service.reconcile(
                    context,
                    approval.id,
                    conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
                    manual=True,
                    note="Independent operator confirmation",
                    receipt={"external_receipt_id": "R-1", "status": "succeeded"},
                )
            return answer

    ledger = ChangingLedger("missing", "success", "success")
    if mode in ("commit", "conflict"):

        async def confirm():
            return await service.reconcile(
                context,
                approval.id,
                conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
                receipt_connector=ledger,
            )

        if mode == "conflict":
            ledger = ChangingLedger("success", "different")
            with pytest.raises(AgentHubError) as rejected:
                await confirm()
            assert rejected.value.code == "RECONCILE_RECEIPT_UNVERIFIED"
        else:
            assert (await confirm()).execution_status == "CONFIRMED_SUCCEEDED"
            assert (await confirm()).execution_status == "CONFIRMED_SUCCEEDED"
    elif mode == "stable":
        evidence = await service.query_external_receipt(
            context, approval.id, receipt_connector=ledger
        )
        assert evidence.verified_conclusion == ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
    else:
        with pytest.raises(AgentHubError) as denied:
            await service.query_external_receipt(context, approval.id, receipt_connector=ledger)
        assert denied.value.code == ("FORBIDDEN" if mode == "revoked" else "ACTION_CLAIM_CHANGED")
    assert ledger.calls == {"stable": 3, "commit": 3, "no_dispatch": 0}.get(mode, 2)
    stored, _, tickets, audits = await _read(db_factory, approval.id, run_id, base["workspace_id"])
    assert stored.execution_attempt_count == 1 and not tickets
    assert len(audits) == int(mode in {"operator", "commit"})
    assert stored.execution_status == (
        "CONFIRMED_SUCCEEDED" if mode in {"operator", "commit"} else "UNKNOWN_OUTCOME"
    )


@pytest.mark.asyncio
async def test_reconcile_confirmed_succeeded_requires_final_output(db_factory) -> None:
    base, context, svc, waiting, approval = await _unknown_outcome(db_factory)
    async with db_factory() as s:
        before = (await s.get(ApprovalModel, approval.id)).execution_attempt_count

    reconciled = await svc.reconcile(
        context,
        approval.id,
        conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
        receipt={"external_receipt_id": "R-1", "status": "succeeded"},
        note="verified on external console",
        manual=True,
    )
    assert reconciled.execution_status == "CONFIRMED_SUCCEEDED"

    stored, run, tickets, audits = await _read(
        db_factory, approval.id, waiting.id, base["workspace_id"]
    )
    assert stored.execution_status == "CONFIRMED_SUCCEEDED"
    assert stored.execution_attempt_count == before  # no re-dispatch happened
    assert stored.executed_at is None
    assert run.status == "NEEDS_ATTENTION" and run.final_output is None
    assert run.completed_at == waiting.completed_at
    assert tickets == []  # zero duplicate write
    assert len(audits) == 1
    meta = audits[0].safe_metadata
    assert meta["conclusion"] == "CONFIRMED_SUCCEEDED"
    assert meta["evidence_kind"] == "MANUAL_DECLARATION"
    assert meta["receipt_sha256"] == canonical_json_hash(
        {"external_receipt_id": "R-1", "status": "succeeded"}
    )
    assert meta["previous_run"] == meta["run"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "previous_failure",
    [
        "ACTION_RECONCILIATION_REQUIRED",
        "ACTION_OUTCOME_UNKNOWN",
        "UNKNOWN_OUTCOME",
    ],
)
async def test_reconcile_confirmed_not_executed_marks_run_failed(
    db_factory, previous_failure
) -> None:
    base, context, svc, waiting, approval = await _unknown_outcome(db_factory)
    previous_executed_at = waiting.completed_at - timedelta(milliseconds=1)
    async with db_factory() as session:
        historical_run = await session.get(AgentRun, waiting.id)
        historical_run.failure_code = previous_failure
        historical_action = await session.get(ApprovalModel, approval.id)
        historical_action.executed_at = previous_executed_at
        await session.commit()
    await svc.reconcile(
        context,
        approval.id,
        conclusion=ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED,
        receipt={"external_receipt_id": "R-2", "status": "absent"},
        manual=True,
        note="Provider confirmed no write",
    )
    stored, run, tickets, audits = await _read(
        db_factory, approval.id, waiting.id, base["workspace_id"]
    )
    assert stored.execution_status == "CONFIRMED_NOT_EXECUTED"
    assert stored.executed_at == previous_executed_at
    assert run is not None and run.status == "FAILED"
    assert run.failure_code == "CONFIRMED_NOT_EXECUTED"
    assert run.completed_at > waiting.completed_at
    assert audits[0].safe_metadata["previous_run"]["failure_code"] == previous_failure
    assert (
        audits[0].safe_metadata["previous_run"]["completed_at"] == waiting.completed_at.isoformat()
    )
    assert audits[0].safe_metadata["run"]["completed_at"] == run.completed_at.isoformat()
    assert tickets == []
    async with db_factory() as session:
        terminal = await session.scalar(
            select(AgentRunEvent).where(
                AgentRunEvent.agent_run_id == run.id,
                AgentRunEvent.payload["status"].as_string() == "FAILED",
            )
        )
    assert terminal.event_type == "run.failed"


@pytest.mark.asyncio
async def test_reconcile_is_idempotent_and_rejects_conflicting_conclusion(db_factory) -> None:
    _base, context, svc, _waiting, approval = await _unknown_outcome(db_factory)
    await svc.reconcile(
        context,
        approval.id,
        conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
        manual=True,
        note="Verified on external console",
    )
    again = await svc.reconcile(
        context, approval.id, conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
    )
    assert again.execution_status == "CONFIRMED_SUCCEEDED"
    with pytest.raises(AgentHubError) as exc:
        await svc.reconcile(
            context, approval.id, conclusion=ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED
        )
    assert exc.value.code == "APPROVAL_ALREADY_RECONCILED"


@pytest.mark.asyncio
async def test_reconcile_rejects_non_unknown_outcome(db_factory) -> None:
    base, gateway = await _seed_approval(db_factory)
    context, _service, _waiting, approval = await _waiting_approval(db_factory, base, gateway)
    context = context.model_copy(update={"permissions": context.permissions | {RECONCILE_ACTION}})
    # Still NOT_STARTED — not reconcilable.
    svc = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    with pytest.raises(AgentHubError) as exc:
        await svc.reconcile(
            context, approval.id, conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
        )
    assert exc.value.code == "APPROVAL_NOT_RECONCILABLE"


@pytest.mark.asyncio
async def test_reconcile_cross_workspace_is_not_found(db_factory) -> None:
    _base, context, svc, _waiting, approval = await _unknown_outcome(db_factory)
    foreign = context.model_copy(update={"workspace_id": str(uuid4())})
    with pytest.raises(AgentHubError) as exc:
        await svc.reconcile(
            foreign, approval.id, conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
        )
    assert exc.value.code == "APPROVAL_NOT_FOUND"


class _ReceiptConnector:
    def __init__(self, status="SUCCEEDED", *, mismatched=False):
        self.status = status
        self.mismatched = mismatched
        self.queries = []

    async def query(self, *, workspace_id, logical_action_id, idempotency_key):
        self.queries.append((workspace_id, logical_action_id, idempotency_key))
        return ReceiptEvidence(
            logical_action_id="another-action" if self.mismatched else logical_action_id,
            idempotency_key=idempotency_key,
            found=self.status != "NOT_FOUND",
            external_status=self.status,
            receipt={"refund_ref": "REF-1"} if self.status != "NOT_FOUND" else None,
            source="external-ledger",
            retrieved_at=datetime.now(UTC).isoformat(),
            authoritative=True,
        )


@pytest.mark.asyncio
async def test_approval_and_reconciliation_permissions_remain_separate(db_factory) -> None:
    base, gateway = await _seed_approval(db_factory)
    _owner_context, _service, _waiting, approval = await _waiting_approval(
        db_factory, base, gateway
    )
    approver = await _add_workspace_member(db_factory, base, "APPROVER")
    reconciler = await _add_workspace_member(db_factory, base, "RECONCILER")
    approver_context = await _workspace_context(db_factory, approver.id, base["workspace_id"])
    reconciler_context = await _workspace_context(db_factory, reconciler.id, base["workspace_id"])
    assert APPROVE_ACTION in approver_context.permissions
    assert RECONCILE_ACTION not in approver_context.permissions
    assert RECONCILE_ACTION in reconciler_context.permissions
    assert APPROVE_ACTION not in reconciler_context.permissions

    svc = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    connector = _ReceiptConnector()
    with pytest.raises(AgentHubError) as receipt_denied:
        await svc.query_external_receipt(
            approver_context,
            approval.id,
            receipt_connector=connector,
        )
    assert receipt_denied.value.code == "FORBIDDEN"
    with pytest.raises(AgentHubError) as reconcile_denied:
        await svc.reconcile(
            approver_context,
            approval.id,
            conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
            manual=True,
            note="Approver lacks reconciliation permission.",
        )
    assert reconcile_denied.value.code == "FORBIDDEN"
    assert connector.queries == []

    decided = await svc.decide(
        approver_context,
        approval.id,
        decision=ApprovalDecisionStatus.APPROVED,
    )
    assert decided.decision_status == ApprovalDecisionStatus.APPROVED
    with pytest.raises(AgentHubError) as decide_denied:
        await svc.decide(
            reconciler_context,
            approval.id,
            decision=ApprovalDecisionStatus.DENIED,
        )
    assert decide_denied.value.code == "FORBIDDEN"

    evidence = await svc.query_external_receipt(
        reconciler_context,
        approval.id,
        receipt_connector=connector,
    )
    assert evidence.verified_conclusion == ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
    assert connector.queries == [
        (approval.workspace_id, approval.logical_action_id, approval.idempotency_key)
    ]


@pytest.mark.asyncio
async def test_self_approval_exemption_uses_current_org_role(db_factory) -> None:
    historical_base, historical_gateway = await _seed_approval(db_factory)
    historical_context, _service, _waiting, historical_approval = await _waiting_approval(
        db_factory, historical_base, historical_gateway
    )
    allowed = await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
        historical_context,
        historical_approval.id,
        decision=ApprovalDecisionStatus.APPROVED,
    )
    assert allowed.decision_status == ApprovalDecisionStatus.APPROVED

    base, gateway = await _seed_approval(db_factory)
    context, _service, _waiting, approval = await _waiting_approval(db_factory, base, gateway)
    async with db_factory() as session:
        membership = await session.get(
            OrganizationMembership,
            (base["organization_id"], base["user"].id),
        )
        assert membership is not None
        membership.role = "MEMBER"
        session.add(
            WorkspaceMembership(
                workspace_id=base["workspace_id"],
                user_id=base["user"].id,
                role="APPROVER",
            )
        )
        await session.commit()

    with pytest.raises(AgentHubError) as denied:
        await ApprovalService(db_factory, approval_evidence=ApprovalEvidence()).decide(
            context,
            approval.id,
            decision=ApprovalDecisionStatus.APPROVED,
        )
    assert denied.value.code == "SELF_APPROVAL_FORBIDDEN"
    async with db_factory() as session:
        stored = await session.get(ApprovalModel, approval.id)
    assert stored.decision_status == ApprovalDecisionStatus.PENDING


@pytest.mark.asyncio
async def test_revoked_member_cannot_decide_reconcile_or_query_receipt(db_factory) -> None:
    base, gateway = await _seed_approval(db_factory)
    context, _service, waiting, approval = await _waiting_approval(db_factory, base, gateway)
    context = context.model_copy(update={"permissions": context.permissions | {RECONCILE_ACTION}})
    svc = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    connector = _ReceiptConnector()
    await svc.query_external_receipt(
        context,
        approval.id,
        receipt_connector=connector,
    )

    async with db_factory() as session:
        membership = await session.get(
            OrganizationMembership,
            (base["organization_id"], base["user"].id),
        )
        assert membership is not None
        await session.delete(membership)
        await session.commit()

    with pytest.raises(AgentHubError) as decide_denied:
        await svc.decide(
            context,
            approval.id,
            decision=ApprovalDecisionStatus.DENIED,
        )
    assert decide_denied.value.code == "FORBIDDEN"
    with pytest.raises(AgentHubError) as reconcile_denied:
        await svc.reconcile(
            context,
            approval.id,
            conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
            manual=True,
            note="Stale context must not authorize reconciliation.",
        )
    assert reconcile_denied.value.code == "FORBIDDEN"
    with pytest.raises(AgentHubError) as receipt_denied:
        await svc.query_external_receipt(
            context,
            approval.id,
            receipt_connector=connector,
        )
    assert receipt_denied.value.code == "FORBIDDEN"
    assert len(connector.queries) == 1

    async with db_factory() as session:
        stored_approval = await session.get(ApprovalModel, approval.id)
        stored_run = await session.get(AgentRun, waiting.run_id)
    assert stored_approval.decision_status == ApprovalDecisionStatus.PENDING
    assert stored_approval.execution_status == ApprovalExecutionStatus.NOT_STARTED
    assert stored_run.status == "WAITING_APPROVAL"


@pytest.mark.asyncio
async def test_http_reconcile_permissions_are_separate_and_tenant_scoped(db_factory) -> None:
    base, _context, _svc, waiting, approval = await _unknown_outcome(db_factory)
    approver = await _add_workspace_member(db_factory, base, "APPROVER")
    reconciler = await _add_workspace_member(db_factory, base, "RECONCILER")
    other_base, _other_gateway = await _seed_approval(db_factory)
    settings = Settings(testing=True)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    connector = _ReceiptConnector()
    configure_receipt_connectors(app, mcp_readers={approval.workspace_id: connector})
    prefix = f"/api/v1/workspaces/{base['workspace_id']}/approvals/{approval.id}"
    approver_client = _client(app, approver.id, settings)
    reconciler_client = _client(app, reconciler.id, settings)
    foreign_client = _client(app, other_base["user"].id, settings)
    try:
        approver_receipt = await approver_client.get(f"{prefix}/external-receipt")
        approver_reconcile = await approver_client.post(
            f"{prefix}/reconcile",
            json={"conclusion": "CONFIRMED_SUCCEEDED", "manual": True, "note": "denied"},
        )
        assert approver_receipt.status_code == 403
        assert approver_reconcile.status_code == 403
        assert connector.queries == []
        async with db_factory() as session:
            unchanged = await session.get(ApprovalModel, approval.id)
        assert unchanged.execution_status == ApprovalExecutionStatus.UNKNOWN_OUTCOME

        reconciler_receipt = await reconciler_client.get(f"{prefix}/external-receipt")
        assert reconciler_receipt.status_code == 200, reconciler_receipt.text
        assert reconciler_receipt.json()["verified_conclusion"] == "CONFIRMED_SUCCEEDED"
        reconciled = await reconciler_client.post(
            f"{prefix}/reconcile",
            json={
                "conclusion": "CONFIRMED_SUCCEEDED",
                "manual": True,
                "note": "Reconciler confirmed the external result.",
            },
        )
        assert reconciled.status_code == 200, reconciled.text
        reconciled_approval = reconciled.json()["approval"]
        assert reconciled_approval["execution_status"] == "CONFIRMED_SUCCEEDED"
        assert reconciled_approval["canonical_arguments"] == {}
        reconciliation = reconciled_approval["safe_result"]["reconciliation"]
        assert reconciliation["conclusion"] == "CONFIRMED_SUCCEEDED"
        assert reconciliation["evidence_kind"] == "MANUAL_DECLARATION"
        assert reconciliation["reconciled_by"] == str(reconciler.id)
        assert "logical_action_id" not in reconciliation
        assert "previous_execution" not in reconciliation
        reconciled_again = await reconciler_client.post(
            f"{prefix}/reconcile",
            json={
                "conclusion": "CONFIRMED_SUCCEEDED",
                "manual": True,
                "note": "Repeated confirmation must stay idempotent.",
            },
        )
        assert reconciled_again.status_code == 200, reconciled_again.text

        foreign_receipt = await foreign_client.get(f"{prefix}/external-receipt")
        foreign_reconcile = await foreign_client.post(
            f"{prefix}/reconcile",
            json={"conclusion": "CONFIRMED_NOT_EXECUTED", "manual": True, "note": "denied"},
        )
        assert foreign_receipt.status_code in {403, 404}
        assert foreign_reconcile.status_code in {403, 404}
        assert len(connector.queries) == 1
    finally:
        await approver_client.aclose()
        await reconciler_client.aclose()
        await foreign_client.aclose()

    async with db_factory() as session:
        stored = await session.get(ApprovalModel, approval.id)
        run = await session.get(AgentRun, waiting.id)
    assert stored.execution_status == ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
    assert run.status == "NEEDS_ATTENTION"


@pytest.mark.asyncio
async def test_independent_approver_resume_uses_original_run_actor(db_factory) -> None:
    base, gateway = await _seed_approval(db_factory)
    model_actors = []
    original_generate = gateway.generate_resolved

    async def record_actor(context, plan, request):
        model_actors.append(context.user_id)
        return await original_generate(context, plan, request)

    gateway.generate_resolved = record_actor
    _context, _service, waiting, approval = await _waiting_approval(db_factory, base, gateway)
    approver = await _add_workspace_member(db_factory, base, "APPROVER")
    settings = Settings(testing=True)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    app.state.agent_run_service = _approval_runtime_service(db_factory, gateway)
    prefix = f"/api/v1/workspaces/{base['workspace_id']}/approvals/{approval.id}"
    approver_client = _client(app, approver.id, settings)
    try:
        response = await approver_client.post(f"{prefix}/approve")
        assert response.status_code == 200, response.text
        assert response.json()["run_status"] == "SUCCEEDED"
    finally:
        await approver_client.aclose()

    async with db_factory() as session:
        stored_approval = await session.get(ApprovalModel, approval.id)
        stored_run = await session.get(AgentRun, waiting.run_id)
        tickets = list(
            await session.scalars(select(Ticket).where(Ticket.workspace_id == base["workspace_id"]))
        )
    assert stored_approval.decided_by == approver.id
    assert stored_approval.decided_by != base["user"].id
    assert stored_run.created_by == base["user"].id
    assert model_actors[-1] == str(base["user"].id)
    assert stored_run.status == "SUCCEEDED"
    assert len(tickets) == 1


@pytest.mark.asyncio
async def test_http_receipt_read_only_and_reconcile_endpoints(db_factory) -> None:
    base, _context, _svc, waiting, approval = await _unknown_outcome(db_factory)
    settings = Settings(testing=True)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    connector = _ReceiptConnector()
    configure_receipt_connectors(app, mcp_readers={approval.workspace_id: connector})
    async with db_factory() as session:
        run = await session.get(AgentRun, waiting.id)
        run.final_output = "Previously persisted graph output."
        run.waiting_approval_id = None
        await session.commit()
    prefix = f"/api/v1/workspaces/{base['workspace_id']}"
    async with _client(app, base["user"].id, settings) as cl:
        receipt = await cl.get(f"{prefix}/approvals/{approval.id}/external-receipt")
        assert receipt.status_code == 200, receipt.text
        rbody = receipt.json()
        assert rbody["found"] is True and rbody["external_status"] == "SUCCEEDED"
        assert rbody["verified_conclusion"] == "CONFIRMED_SUCCEEDED"
        # read-only: approval is still UNKNOWN_OUTCOME after querying the receipt
        async with db_factory() as s:
            assert (await s.get(ApprovalModel, approval.id)).execution_status == "UNKNOWN_OUTCOME"

        reconciled = await cl.post(
            f"{prefix}/approvals/{approval.id}/reconcile",
            json={
                "conclusion": "CONFIRMED_SUCCEEDED",
                "receipt": {"refund_ref": "FORGED"},
                "note": "verified via console",
            },
        )
        assert reconciled.status_code == 200, reconciled.text
        body = reconciled.json()
        assert body["approval"]["execution_status"] == "CONFIRMED_SUCCEEDED"
        assert body["run_status"] == "SUCCEEDED" and body["run_id"] == str(waiting.id)
        metadata = body["approval"]["safe_result"]["reconciliation"]
        assert metadata["logical_action_id"] == approval.logical_action_id
        assert metadata["evidence_kind"] == "VERIFIED_RECEIPT"
        assert metadata["source"] == "external-ledger" and metadata["retrieved_at"]
        assert metadata["receipt_sha256"] == canonical_json_hash({"refund_ref": "REF-1"})
        assert (
            connector.queries
            == [(approval.workspace_id, approval.logical_action_id, approval.idempotency_key)] * 2
        )

        # cross-workspace access is denied
        foreign = await cl.get(
            f"/api/v1/workspaces/{uuid4()}/approvals/{approval.id}/external-receipt"
        )
        assert foreign.status_code in (403, 404)

    _, run, tickets, audits = await _read(
        db_factory, approval.id, waiting.id, approval.workspace_id
    )
    assert run.failure_code is None and run.completed_at > waiting.completed_at
    assert tickets == [] and len(audits) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["unavailable", "not_found", "demo", "mismatch", "conflict"])
async def test_unverified_or_conflicting_receipt_stays_pending(db_factory, variant) -> None:
    base, context, svc, waiting, approval = await _unknown_outcome(db_factory)
    demo = LocalMcpReceiptConnector()
    demo.register(approval.idempotency_key, external_status="SUCCEEDED", receipt={"ref": "demo"})
    connector = {
        "unavailable": None,
        "not_found": _ReceiptConnector("NOT_FOUND"),
        "demo": demo,
        "mismatch": _ReceiptConnector(mismatched=True),
        "conflict": _ReceiptConnector("NOT_EXECUTED"),
    }[variant]
    with pytest.raises(AgentHubError) as exc:
        await svc.reconcile(
            context,
            approval.id,
            conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
            receipt={"ref": "client-claim"},
            receipt_connector=connector,
        )
    assert exc.value.code == (
        "RECONCILE_RECEIPT_CONFLICT" if variant == "conflict" else "RECONCILE_RECEIPT_UNVERIFIED"
    )
    stored, run, tickets, audits = await _read(
        db_factory, approval.id, waiting.id, base["workspace_id"]
    )
    assert stored.execution_status == "UNKNOWN_OUTCOME"
    assert run.status == "NEEDS_ATTENTION" and run.completed_at == waiting.completed_at
    assert tickets == [] and audits == []


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True])
async def test_reconcile_aggregates_two_uncertain_actions(db_factory, concurrent) -> None:
    base, context, svc, run_id, first = await _approved_action(db_factory)
    async with approval_lease(db_factory, run_id, resume_approval_id=first.id) as owner:
        second = await svc.create_or_get(
            context,
            run_id=run_id,
            owner=owner,
            agent_version_id=first.agent_version_id,
            tool_revision_id=first.tool_revision_id,
            tool_identity=first.tool_identity,
            arguments=first.canonical_arguments,
            input_schema=_tool_spec()["input_schema"],
            proposal_ordinal=2,
        )
    assert second.id != first.id
    await svc.decide(context, second.id, decision=ApprovalDecisionStatus.APPROVED)
    assert await svc.claim_execution(context, first.id) is not None
    assert await svc.claim_execution(context, second.id) is not None
    waiting = await _recover_expired_worker(db_factory, context, run_id)

    async def reconcile(action, conclusion):
        return await svc.reconcile(
            context, action.id, conclusion=conclusion, manual=True, note="Checked ledger"
        )

    failed = ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED
    succeeded = ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
    if concurrent:
        await asyncio.gather(
            reconcile(first, failed), reconcile(second, succeeded), reconcile(first, failed)
        )
    else:
        await reconcile(first, failed)
        _, run, _, _ = await _read(db_factory, first.id, waiting.id, base["workspace_id"])
        assert run.status == "NEEDS_ATTENTION" and run.completed_at == waiting.completed_at
        await reconcile(second, succeeded)

    for action, expected in [(first, failed), (second, succeeded)]:
        stored, run, tickets, audits = await _read(
            db_factory, action.id, waiting.id, base["workspace_id"]
        )
        assert stored.execution_status == expected and stored.execution_attempt_count == 1
        assert run.status == "FAILED" and run.completed_at > waiting.completed_at
        assert tickets == [] and len(audits) == 1
    async with db_factory() as session:
        events = list(
            await session.scalars(
                select(AgentRunEvent).where(
                    AgentRunEvent.agent_run_id == waiting.id,
                    AgentRunEvent.payload["status"].as_string() == "FAILED",
                )
            )
        )
    assert len(events) == 1
