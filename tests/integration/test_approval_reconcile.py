"""Acceptance tests for manual UNKNOWN_OUTCOME reconciliation (Milestone 1)."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.app import create_app
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.approvals import (
    ApprovalDecisionStatus,
    ApprovalExecutionStatus,
    ApprovalService,
)
from packages.approvals.models import Approval as ApprovalModel
from packages.approvals.receipt_connector import LocalMcpReceiptConnector, ReceiptEvidence
from packages.approvals.reconciliation import ApprovalReconciliationService
from packages.control_plane.models import AuditLog
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.tools.models import Ticket
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_approval_resume_and_binding_safety import (
    _seed_approval,
    _tool_spec,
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


async def _claimed_action(factory):
    base, gateway = await _seed_approval(factory)
    context, _service, waiting, approval = await _waiting_approval(factory, base, gateway)
    svc = ApprovalService(factory)
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    assert await svc.claim_execution(context, approval.id) is not None
    return base, context, svc, waiting.run_id, approval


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
async def test_http_receipt_read_only_and_reconcile_endpoints(db_factory) -> None:
    base, _context, _svc, waiting, approval = await _unknown_outcome(db_factory)
    settings = Settings(testing=True)
    app = create_app(settings)
    app.state.db_session_factory = db_factory
    connector = _ReceiptConnector()
    app.state.receipt_connector = connector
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
    base, context, svc, run_id, first = await _claimed_action(db_factory)
    second = await svc.create_or_get(
        context,
        run_id=run_id,
        agent_version_id=first.agent_version_id,
        tool_revision_id=first.tool_revision_id,
        tool_identity=first.tool_identity,
        arguments=first.canonical_arguments,
        input_schema=_tool_spec()["input_schema"],
        proposal_ordinal=2,
    )
    assert second.id != first.id
    await svc.decide(context, second.id, decision=ApprovalDecisionStatus.APPROVED)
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
