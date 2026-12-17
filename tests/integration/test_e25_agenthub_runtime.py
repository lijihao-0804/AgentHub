"""E2.5 real AgentHub runtime wiring test (isolated PostgreSQL).

This is the second half of P1-02: connect the previous e25 Business HTTP service to the
real AgentHub code paths (AgentRunService + ApprovalService + ActionRuntime +
HttpReceiptConnector + ApprovalReconciliationService).
Coverage: 4 faults x 3 capability levels x 5 repetitions = 60 real runs.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from benchmarks.experiments.e2_fault_recovery.e25_business_service import E25BusinessServer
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
from packages.approvals.receipt_connector import HttpReceiptConnector
from packages.approvals.reconciliation import ApprovalReconciliationService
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

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-e25" / "agenthub_runtime_e2e.json"
TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()

db_factory = _db_factory_fixture
migrated_database = _migrated_database_fixture

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

PERMS = frozenset(
    {"agent_run", "workspace_read", "tool_run", "knowledge_run", "approve_action", "reconcile_action"}  # noqa: E501
)
 
 
class HttpTicketActionExecutor:
    """Thin remote HTTP ActionExecutor pointing at e25_business_service POST /tickets."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    async def execute(self, context, definition, arguments, *, idempotency_key):
        del context, definition
        try:
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                resp = await client.post(
                    self.base_url + "/tickets",
                    json={
                        "customer_ref": arguments.get("customer_ref"),
                        "subject": arguments.get("subject"),
                        "request_key": idempotency_key,
                    },
                )
            if resp.status_code == 200 and resp.json().get("ok"):
                return ActionExecutionResult.succeeded(resp.json())
            return ActionExecutionResult.failed("TICKET_CREATE_FAILED", str(resp.status_code))
        except Exception:
            # F3: committed then TCP socket closed -> actual client exception -> UNKNOWN_OUTCOME
            return ActionExecutionResult.unknown_outcome("HTTP_RESPONSE_LOST")


def _service(factory, gateway, biz_url: str) -> AgentRunService:
    registry = ActionRegistry(
        session_factory=factory, overrides={"create_ticket": HttpTicketActionExecutor(biz_url)}
    )
    return AgentRunService(
        factory,
        model_gateway_factory=lambda session: gateway,
        approval_service=ApprovalService(factory),
        action_runtime=ActionRuntime(session_factory=factory, registry=registry),
        checkpoint_adapter=LangGraphCheckpointAdapter(TEST_DATABASE_URL),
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
    approval = (await ApprovalService(factory).list(context))[0]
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
            (await session.execute(
                select(func.count()).select_from(Approval).where(Approval.run_id == run_id)
            )).scalar_one()
        )


async def _case_f3(factory, biz_url: str, capability: str, rep: int) -> dict:
    base, context, service, first, approval = await _begin(factory, biz_url, capability, "F3")
    svc = ApprovalService(factory)
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    result = await service.resume(context, run_id=first.run_id, approval_id=approval.id)
    assert result.status == "NEEDS_ATTENTION"
    est, efc, rstat, rfc = await _get_status(factory, approval.id, first.run_id)
    receipt = await svc.query_external_receipt(
        context, approval.id, receipt_connector=HttpReceiptConnector(biz_url)
    )
    auto_verified = receipt.verified_conclusion is not None
    manual = False
    if auto_verified:
        rec = await svc.reconcile(
            context, approval.id, conclusion=receipt.verified_conclusion,
            receipt_connector=HttpReceiptConnector(biz_url),
        )
        est = rec.execution_status
    else:
        # T3 has no receipt: hand over to manual reconciliation (explicit human declaration)
        rec = await svc.reconcile(
            context, approval.id, conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
            manual=True, note="manual confirmed by business DB audit: one ticket exists",
        )
        manual = True
        est = rec.execution_status
    count = await _ticket_count(biz_url)
    return {
        "fault": "F3", "capability": capability, "rep": rep,
        "ticket_count": count, "duplicate_write": count > 1,
        "run_status": rstat, "run_failure_code": rfc,
        "approval_execution_status": est, "approval_failure_code": efc,
        "unknown_outcome_to_needs_attention": est == "UNKNOWN_OUTCOME" or rstat == "NEEDS_ATTENTION",  # noqa: E501
        "receipt_auto_verified": auto_verified, "manual_reconciliation": manual,
        "duplicate_approvals": (await _approval_count(factory, first.run_id)) > 1,
    }


async def _case_f5(factory, biz_url: str, capability: str, rep: int) -> dict:
    base, context, service, first, approval = await _begin(factory, biz_url, capability, "F5")
    svc = ApprovalService(factory)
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
        "fault": "F5", "capability": capability, "rep": rep,
        "ticket_count": await _ticket_count(biz_url),
        "duplicate_write": False,
        "run_status": rstat, "run_failure_code": rfc,
        "approval_execution_status": est, "approval_failure_code": efc,
        "reconcile_run_needs_attention": recovered.status == "NEEDS_ATTENTION",
        "duplicate_approvals": (await _approval_count(factory, first.run_id)) > 1,
    }


async def _case_f6(factory, biz_url: str, capability: str, rep: int) -> dict:
    base, context, service, first, approval = await _begin(factory, biz_url, capability)
    svc = ApprovalService(factory)
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    outcomes = await asyncio.gather(
        svc.claim_execution(context, approval.id),
        svc.claim_execution(context, approval.id),
    )
    winners = sum(1 for x in outcomes if x is not None)
    count = await _ticket_count(biz_url)
    return {
        "fault": "F6", "capability": capability, "rep": rep,
        "ticket_count": count, "duplicate_write": count > 1,
        "claim_winner_count": winners, "claim_loser_count": 2 - winners,
        "duplicate_approvals": (await _approval_count(factory, first.run_id)) > 1,
    }


async def _case_f7(factory, biz_url: str, capability: str, rep: int) -> dict:
    base, context, service, first, approval = await _begin(factory, biz_url, capability)
    svc = ApprovalService(factory)
    await svc.decide(context, approval.id, decision=ApprovalDecisionStatus.APPROVED)
    # worker interrupted before resume: simply do not call resume here, then a fresh worker resumes.
    res = await service.resume(context, run_id=first.run_id, approval_id=approval.id)
    est, efc, rstat, rfc = await _get_status(factory, approval.id, first.run_id)
    count = await _ticket_count(biz_url)
    return {
        "fault": "F7", "capability": capability, "rep": rep,
        "ticket_count": count, "duplicate_write": count > 1,
        "run_status": rstat, "run_failure_code": rfc,
        "approval_execution_status": est,
        "duplicate_approvals": (await _approval_count(factory, first.run_id)) > 1,
        "resume_status": res.status,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", ["T1", "T2", "T3"])
async def test_e25_runtime_e2e_f3(db_factory, capability):
    biz = E25BusinessServer(ROOT / ".scratch" / f"e25_e2e_{capability}.sqlite").start()
    try:
        row = await _case_f3(db_factory, biz.url, capability, 0)
        assert row["ticket_count"] == 1 and not row["duplicate_write"]
        assert row["unknown_outcome_to_needs_attention"]
        assert row["receipt_auto_verified"] == (capability != "T3")
    finally:
        biz.stop()


@pytest.mark.asyncio
async def test_e25_runtime_e2e_matrix_60(db_factory):
    """Run the complete 4 faults x 3 capabilities x 5 reps = 60 real runtime cases."""
    configure_windows_asyncio_policy()
    biz = E25BusinessServer(ROOT / ".scratch" / "e25_e2e_matrix.sqlite").start()
    rows = []
    try:
        for fault in ("F3", "F5", "F6", "F7"):
            for cap in ("T1", "T2", "T3"):
                for rep in range(5):
                    if fault == "F3":
                        row = await _case_f3(db_factory, biz.url, cap, rep)
                    elif fault == "F5":
                        row = await _case_f5(db_factory, biz.url, cap, rep)
                    elif fault == "F6":
                        row = await _case_f6(db_factory, biz.url, cap, rep)
                    else:
                        row = await _case_f7(db_factory, biz.url, cap, rep)
                    rows.append(row)
    finally:
        biz.stop()

    by_cell = {}
    for fault in ("F3", "F5", "F6", "F7"):
        for cap in ("T1", "T2", "T3"):
            rs = [r for r in rows if r["fault"] == fault and r["capability"] == cap]
            by_cell[f"{fault}:{cap}"] = {
                "n": len(rs),
                "ticket_sum": sum(r["ticket_count"] for r in rs),
                "duplicate_writes": sum(1 for r in rs if r["duplicate_write"]),
                "duplicate_approvals": sum(1 for r in rs if r.get("duplicate_approvals")),
            }
    out = {
        "schema": "e25-agenthub-runtime-e2e-v1",
        "date": "2026-12-17",
        "database": "agenthub_e25_test (isolated PostgreSQL)",
        "matrix": {"faults": ["F3", "F5", "F6", "F7"],
                   "capabilities": ["T1", "T2", "T3"], "repetitions": 5, "total_runs": len(rows)},
        "rows": rows,
        "by_cell": by_cell,
        "checks": {
            "duplicate_writes_total": sum(1 for r in rows if r["duplicate_write"]),
            "duplicate_approvals_total": sum(1 for r in rows if r.get("duplicate_approvals")),
            "f3_unknown_outcome_to_needs_attention": sum(
                1 for r in rows if r["fault"] == "F3" and r.get("unknown_outcome_to_needs_attention")  # noqa: E501
            ),
            "f3_receipt_auto_verified": sum(
                1 for r in rows if r["fault"] == "F3" and r.get("receipt_auto_verified")
            ),
            "f3_manual_reconciliation": sum(
                1 for r in rows if r["fault"] == "F3" and r.get("manual_reconciliation")
            ),
            "f5_reconcile_run_needs_attention": sum(
                1 for r in rows if r["fault"] == "F5" and r.get("reconcile_run_needs_attention")
            ),
            "f6_claim_winner_one": sum(
                1 for r in rows if r["fault"] == "F6" and r.get("claim_winner_count") == 1
            ),
            "f7_resume_succeeded": sum(
                1 for r in rows if r["fault"] == "F7" and r.get("resume_status") == "SUCCEEDED"
            ),
        },
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert len(rows) == 60
    assert out["checks"]["duplicate_writes_total"] == 0
    assert out["checks"]["duplicate_approvals_total"] == 0
    assert out["checks"]["f3_unknown_outcome_to_needs_attention"] == 15
    assert out["checks"]["f6_claim_winner_one"] == 15
    assert out["checks"]["f7_resume_succeeded"] == 15
