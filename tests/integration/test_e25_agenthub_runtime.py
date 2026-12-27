"""PostgreSQL runtime recovery with a loopback ticket service."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from apps.run_policies import run_policies
from packages.agent_runtime.adapters.langgraph import (
    LangGraphCheckpointAdapter,
    configure_windows_asyncio_policy,
)
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import (
    ApprovalDecisionStatus,
    ApprovalExecutionStatus,
    ApprovalService,
)
from packages.approvals.models import Approval
from packages.approvals.reconciliation import ApprovalReconciliationService
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.tools.actions import (
    ActionExecutionResult,
    ActionRegistry,
    ActionRuntime,
)
from tests.integration.test_approval_resume_and_binding_safety import _seed_approval
from tests.integration.test_m5a_approval_runtime import db_factory as _db_factory_fixture
from tests.integration.test_m5a_approval_runtime import (
    migrated_database as _migrated_database_fixture,
)
from tests.support.runtime_recovery_http import RuntimeTicketServer

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()

db_factory = _db_factory_fixture
migrated_database = _migrated_database_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

PERMS = frozenset(
    {
        "agent_run",
        "workspace_read",
        "tool_run",
        "knowledge_run",
        "approve_action",
        "reconcile_action",
    }  # noqa: E501
)


class HttpTicketActionExecutor:
    """Thin remote HTTP ActionExecutor pointing at e25_business_service POST /tickets."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    async def execute(self, context, definition, arguments, *, idempotency_key):
        del definition
        try:
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                resp = await client.post(
                    self.base_url + "/tickets",
                    json={
                        "customer_ref": arguments.get("customer_ref"),
                        "subject": arguments.get("subject"),
                        "workspace_id": context.workspace_id,
                        # ApprovalService binds the logical action as the executor's key.
                        "logical_action_id": idempotency_key,
                        "request_key": idempotency_key,
                    },
                )
            if resp.status_code == 200 and resp.json().get("ok"):
                return ActionExecutionResult.succeeded(resp.json())
            return ActionExecutionResult.failed("TICKET_CREATE_FAILED", str(resp.status_code))
        except httpx.TransportError:
            # F3: committed then TCP socket closed -> actual client exception -> UNKNOWN_OUTCOME
            return ActionExecutionResult.unknown_outcome("HTTP_RESPONSE_LOST")


def _service(factory, gateway, biz_url: str) -> AgentRunService:
    registry = ActionRegistry(
        session_factory=factory, overrides={"create_ticket": HttpTicketActionExecutor(biz_url)}
    )
    return AgentRunService(
        factory,
        model_gateway_factory=lambda session: gateway,
        approval_service=ApprovalService(factory, approval_evidence=ApprovalEvidence()),
        action_runtime=ActionRuntime(session_factory=factory, registry=registry),
        checkpoint_adapter=LangGraphCheckpointAdapter(TEST_DATABASE_URL),
        **run_policies(),
    )


async def _begin(factory, biz_url: str, capability: str, fault: str | None = None):
    async with httpx.AsyncClient(trust_env=False) as c:
        await c.post(biz_url + "/reset", json={"capability": capability})
        if fault:
            await c.post(biz_url + "/faults", json={"fault": fault})
    base, gateway = await _seed_approval(factory)
    context = base["context"].model_copy(update={"permissions": PERMS})
    service = _service(factory, gateway, biz_url)
    first = await service.run(
        context, agent_version_id=base["version"].id, input_text="controlled action"
    )
    assert first.status == "WAITING_APPROVAL", (first.status, first.failure_code)
    approval = (await ApprovalService(factory, approval_evidence=ApprovalEvidence()).list(context))[
        0
    ]
    return base, context, service, first, approval


async def _get_status(factory, approval_id, run_id):
    async with factory() as session:
        a = await session.get(Approval, approval_id)
        r = await session.get(AgentRun, run_id)
        return (
            a.execution_status,
            a.failure_code,
            r.status,
            r.failure_code,
        )


async def _ticket_count(biz_url: str) -> int:
    async with httpx.AsyncClient(trust_env=False) as client:
        return int((await client.get(biz_url + "/audit")).json()["ticket_count"])


async def _approval_count(factory, run_id) -> int:
    async with factory() as session:
        return int(
            (
                await session.execute(
                    select(func.count()).select_from(Approval).where(Approval.run_id == run_id)
                )
            ).scalar_one()
        )


async def _case_f3(factory, biz: RuntimeTicketServer, capability: str, rep: int) -> dict:
    biz_url = biz.url
    base, context, service, first, approval = await _begin(factory, biz_url, capability, "F3")
    svc = ApprovalService(factory, approval_evidence=ApprovalEvidence())
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    result = await service.resume(context, run_id=first.run_id, approval_id=approval.id)
    assert result.status == "NEEDS_ATTENTION"
    est, efc, rstat, rfc = await _get_status(factory, approval.id, first.run_id)
    assert est == ApprovalExecutionStatus.UNKNOWN_OUTCOME
    manual = False
    with biz.receipt_reader() as (reader, statuses):
        receipt = await svc.query_external_receipt(context, approval.id, receipt_connector=reader)
        auto_verified = receipt.verified_conclusion is not None
        if auto_verified:
            assert receipt.verified_conclusion == ApprovalExecutionStatus.CONFIRMED_SUCCEEDED
            rec = await svc.reconcile(
                context,
                approval.id,
                conclusion=receipt.verified_conclusion,
                receipt_connector=reader,
            )
            assert statuses == [200, 200]
            est = rec.execution_status
    if not auto_verified:
        # Only a real refusal of the receipt endpoint may go to the manual audit.
        assert statuses == [403]
        assert await _ticket_count(biz_url) == 1
        rec = await svc.reconcile(
            context,
            approval.id,
            conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
            manual=True,
            note="manual confirmed by business DB audit: one ticket exists",
        )
        manual = True
        est = rec.execution_status
    count = await _ticket_count(biz_url)
    return {
        "fault": "F3",
        "capability": capability,
        "rep": rep,
        "ticket_count": count,
        "duplicate_write": count > 1,
        "run_status": rstat,
        "run_failure_code": rfc,
        "approval_execution_status": est,
        "approval_failure_code": efc,
        "unknown_outcome_to_needs_attention": est == "UNKNOWN_OUTCOME"
        or rstat == "NEEDS_ATTENTION",  # noqa: E501
        "receipt_auto_verified": auto_verified,
        "manual_reconciliation": manual,
        "duplicate_approvals": (await _approval_count(factory, first.run_id)) > 1,
    }


async def _case_f5(factory, biz_url: str, capability: str, rep: int) -> dict:
    base, context, service, first, approval = await _begin(factory, biz_url, capability, "F5")
    svc = ApprovalService(factory, approval_evidence=ApprovalEvidence())
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    claimed = await svc.claim_execution(context, approval.id)
    assert claimed is not None and claimed.execution_status == "CLAIMED"
    # Worker dies after claim: run lease remains stale so reconcile_run must recover it.
    async with factory() as session:
        run = await session.get(AgentRun, first.run_id)
        run.status = "RUNNING"
        run.completed_at = None
        run.execution_owner = "lost-worker-e25"
        run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    recovered = await ApprovalReconciliationService(factory).reconcile_run(
        context, first.run_id, checkpoint_exists=True
    )
    est, efc, rstat, rfc = await _get_status(factory, approval.id, first.run_id)
    return {
        "fault": "F5",
        "capability": capability,
        "rep": rep,
        "ticket_count": await _ticket_count(biz_url),
        "duplicate_write": False,
        "run_status": rstat,
        "run_failure_code": rfc,
        "approval_execution_status": est,
        "approval_failure_code": efc,
        "reconcile_run_needs_attention": recovered.status == "NEEDS_ATTENTION",
        "duplicate_approvals": (await _approval_count(factory, first.run_id)) > 1,
    }


async def _case_f6(factory, biz_url: str, capability: str, rep: int) -> dict:
    base, context, service, first, approval = await _begin(factory, biz_url, capability)
    svc = ApprovalService(factory, approval_evidence=ApprovalEvidence())
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    outcomes = await asyncio.gather(
        svc.claim_execution(context, approval.id),
        svc.claim_execution(context, approval.id),
    )
    winners = sum(1 for x in outcomes if x is not None)
    count = await _ticket_count(biz_url)
    return {
        "fault": "F6",
        "capability": capability,
        "rep": rep,
        "ticket_count": count,
        "duplicate_write": count > 1,
        "claim_winner_count": winners,
        "claim_loser_count": 2 - winners,
        "duplicate_approvals": (await _approval_count(factory, first.run_id)) > 1,
    }


async def _case_f7(factory, biz_url: str, capability: str, rep: int) -> dict:
    base, context, service, first, approval = await _begin(factory, biz_url, capability)
    svc = ApprovalService(factory, approval_evidence=ApprovalEvidence())
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    # worker interrupted before resume: simply do not call resume here, then a fresh worker resumes.
    res = await service.resume(context, run_id=first.run_id, approval_id=approval.id)
    est, efc, rstat, rfc = await _get_status(factory, approval.id, first.run_id)
    count = await _ticket_count(biz_url)
    return {
        "fault": "F7",
        "capability": capability,
        "rep": rep,
        "ticket_count": count,
        "duplicate_write": count > 1,
        "run_status": rstat,
        "run_failure_code": rfc,
        "approval_execution_status": est,
        "duplicate_approvals": (await _approval_count(factory, first.run_id)) > 1,
        "resume_status": res.status,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", ["T1", "T2", "T3"])
async def test_e25_runtime_e2e_f3(db_factory, capability, tmp_path):
    biz = RuntimeTicketServer(tmp_path / "business.sqlite").start()
    try:
        row = await _case_f3(db_factory, biz, capability, 0)
        assert row["ticket_count"] == 1 and not row["duplicate_write"]
        assert row["unknown_outcome_to_needs_attention"]
        assert row["receipt_auto_verified"] == (capability != "T3")
    finally:
        biz.stop()


@pytest.mark.asyncio
async def test_e25_runtime_e2e_matrix_60(db_factory, tmp_path):
    """Run the complete 4 faults x 3 capabilities x 5 reps = 60 real runtime cases."""
    configure_windows_asyncio_policy()
    biz = RuntimeTicketServer(tmp_path / "business.sqlite").start()
    rows = []
    try:
        for fault in ("F3", "F5", "F6", "F7"):
            for cap in ("T1", "T2", "T3"):
                for rep in range(5):
                    if fault == "F3":
                        row = await _case_f3(db_factory, biz, cap, rep)
                    elif fault == "F5":
                        row = await _case_f5(db_factory, biz.url, cap, rep)
                    elif fault == "F6":
                        row = await _case_f6(db_factory, biz.url, cap, rep)
                    else:
                        row = await _case_f7(db_factory, biz.url, cap, rep)
                    rows.append(row)
    finally:
        biz.stop()
    assert len(rows) == 60
    assert all(row["ticket_count"] <= 1 and not row["duplicate_approvals"] for row in rows)
    f3 = [row for row in rows if row["fault"] == "F3"]
    assert all(row["ticket_count"] == 1 and row["unknown_outcome_to_needs_attention"] for row in f3)
    assert sum(row["receipt_auto_verified"] for row in f3) == 10
    assert sum(row["manual_reconciliation"] for row in f3) == 5
    assert all(row["reconcile_run_needs_attention"] for row in rows if row["fault"] == "F5")
    assert all(row["claim_winner_count"] == 1 for row in rows if row["fault"] == "F6")
    assert all(row["resume_status"] == "SUCCEEDED" for row in rows if row["fault"] == "F7")
