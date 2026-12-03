"""Acceptance tests for manual UNKNOWN_OUTCOME reconciliation (Milestone 1)."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.app import create_app
from packages.agent_runtime.models import AgentRun
from packages.approvals import (
    ApprovalDecisionStatus,
    ApprovalExecutionStatus,
    ApprovalService,
)
from packages.approvals.models import Approval as ApprovalModel
from packages.approvals.receipt_connector import demo_receipt_connector
from packages.control_plane.models import AuditLog
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.tools.models import Ticket
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_approval_resume_and_binding_safety import (
    _seed_approval,
    _waiting_approval,
)
from tests.integration.test_m5a_approval_runtime import (
    db_factory as _db_factory_fixture,
)
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_database_fixture,
)

# Re-export the shared fixtures under their canonical names for pytest discovery.
db_factory = _db_factory_fixture
migrated_database = _migrated_database_fixture

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _unknown_outcome(factory):
    base, gateway = await _seed_approval(factory)
    context, _service, waiting, approval = await _waiting_approval(factory, base, gateway)
    svc = ApprovalService(factory)
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    await svc.claim_execution(context, approval.id)
    await svc.complete_execution(
        context,
        approval.id,
        status=ApprovalExecutionStatus.UNKNOWN_OUTCOME,
        failure_code="ACTION_OUTCOME_UNKNOWN",
        safe_failure_message="Outcome needs reconciliation.",
    )
    # The reconciliation sweeper moves the owning run to NEEDS_ATTENTION.
    async with factory() as s:
        run = await s.get(AgentRun, waiting.run_id)
        run.status = "NEEDS_ATTENTION"
        await s.commit()
    return base, context, svc, waiting, approval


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


@pytest.mark.asyncio
async def test_reconcile_confirmed_succeeded_advances_run_and_audits(db_factory) -> None:
    base, context, svc, waiting, approval = await _unknown_outcome(db_factory)
    async with db_factory() as s:
        before = (await s.get(ApprovalModel, approval.id)).execution_attempt_count

    reconciled = await svc.reconcile(
        context,
        approval.id,
        conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
        receipt={"external_receipt_id": "R-1", "status": "succeeded"},
        note="verified on external console",
    )
    assert reconciled.execution_status == "CONFIRMED_SUCCEEDED"

    stored, run, tickets, audits = await _read(
        db_factory, approval.id, waiting.run_id, base["workspace_id"]
    )
    assert stored.execution_status == "CONFIRMED_SUCCEEDED"
    assert stored.execution_attempt_count == before  # no re-dispatch happened
    assert run is not None and run.status == "SUCCEEDED"
    assert tickets == []  # zero duplicate write
    assert len(audits) == 1
    meta = audits[0].safe_metadata
    assert meta["conclusion"] == "CONFIRMED_SUCCEEDED" and meta["receipt_present"] is True


@pytest.mark.asyncio
async def test_reconcile_confirmed_not_executed_marks_run_failed(db_factory) -> None:
    base, context, svc, waiting, approval = await _unknown_outcome(db_factory)
    await svc.reconcile(
        context,
        approval.id,
        conclusion=ApprovalExecutionStatus.CONFIRMED_NOT_EXECUTED,
        receipt={"external_receipt_id": "R-2", "status": "absent"},
    )
    stored, run, tickets, audits = await _read(
        db_factory, approval.id, waiting.run_id, base["workspace_id"]
    )
    assert stored.execution_status == "CONFIRMED_NOT_EXECUTED"
    assert run is not None and run.status == "FAILED"
    assert tickets == []


@pytest.mark.asyncio
async def test_reconcile_is_idempotent_and_rejects_conflicting_conclusion(db_factory) -> None:
    _base, context, svc, _waiting, approval = await _unknown_outcome(db_factory)
    await svc.reconcile(
        context, approval.id, conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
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
    # Still NOT_STARTED — not reconcilable.
    svc = ApprovalService(db_factory)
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


@pytest.mark.asyncio
async def test_http_receipt_read_only_and_reconcile_endpoints(db_factory) -> None:
    base, _context, _svc, waiting, approval = await _unknown_outcome(db_factory)
    settings = Settings(testing=True)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    demo_receipt_connector.reset()
    demo_receipt_connector.register(
        approval.idempotency_key, external_status="SUCCEEDED", receipt={"refund_ref": "REF-1"}
    )
    app.state.receipt_connector = demo_receipt_connector
    prefix = f"/api/v1/workspaces/{base['workspace_id']}"
    async with _client(app, base["user"].id, settings) as cl:
        receipt = await cl.get(f"{prefix}/approvals/{approval.id}/external-receipt")
        assert receipt.status_code == 200, receipt.text
        rbody = receipt.json()
        assert rbody["found"] is True and rbody["external_status"] == "SUCCEEDED"
        # read-only: approval is still UNKNOWN_OUTCOME after querying the receipt
        async with db_factory() as s:
            assert (await s.get(ApprovalModel, approval.id)).execution_status == "UNKNOWN_OUTCOME"

        reconciled = await cl.post(
            f"{prefix}/approvals/{approval.id}/reconcile",
            json={
                "conclusion": "CONFIRMED_SUCCEEDED",
                "receipt": {"refund_ref": "REF-1"},
                "note": "verified via console",
            },
        )
        assert reconciled.status_code == 200, reconciled.text
        body = reconciled.json()
        assert body["approval"]["execution_status"] == "CONFIRMED_SUCCEEDED"
        assert body["run_status"] == "SUCCEEDED" and body["run_id"] == str(waiting.run_id)

        # cross-workspace access is denied
        foreign = await cl.get(
            f"/api/v1/workspaces/{uuid4()}/approvals/{approval.id}/external-receipt"
        )
        assert foreign.status_code in (403, 404)

