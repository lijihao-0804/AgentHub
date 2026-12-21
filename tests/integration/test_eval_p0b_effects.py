"""P0-B independent effects audit. Requires disposable PostgreSQL."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from benchmarks.experiments.e2_fault_recovery.mock_aftersales import start_server
from packages.agent_runtime.adapters.langgraph import (
    LangGraphCheckpointAdapter,
    PostgresCheckpointProbe,
)
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.approvals import ApprovalDecisionStatus, ApprovalExecutionStatus, ApprovalService
from packages.approvals.receipt_connector import ReceiptEvidence
from packages.approvals.reconciliation import ApprovalReconciliationService
from packages.control_plane.rbac import RECONCILE_ACTION
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring.approval_metrics import compute_approval_metrics
from packages.tools.actions import ActionExecutionResult
from tests.integration.test_enhancement3bc_mcp_write_approval import (
    ARGUMENTS,
    TEST_DATABASE_URL,
    ScriptedGateway,
    published,
    service,
)
from tests.integration.test_enhancement3bc_mcp_write_approval import (
    db_factory as db_factory,
)
from tests.integration.test_enhancement3bc_mcp_write_approval import (
    migrated_database as migrated_database,
)
from tests.integration.test_enhancement3bc_mcp_write_approval import (
    remote as remote,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest.mark.parametrize("decision", ["PENDING", "DENIED", "APPROVED"])
async def test_unclaimed_success_cannot_replace_execution(db_factory, decision, remote):
    base = await published(db_factory)
    ctx = base["context"]
    run = await service(
        db_factory, ScriptedGateway(), remote, LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    ).run(ctx, agent_version_id=base["version"].id, input_text="synthetic")
    assert run.status == "WAITING_APPROVAL"
    svc = ApprovalService(db_factory)
    (row,) = await svc.list(ctx)
    if decision != "PENDING":
        await svc.decide(ctx, row.id, decision=ApprovalDecisionStatus(decision))
    with pytest.raises(AgentHubError) as err:
        await svc.complete_execution(ctx, row.id, status=ApprovalExecutionStatus.SUCCEEDED)
    assert err.value.code == "ACTION_NOT_CLAIMED"
    assert (await svc.get(ctx, row.id)).execution_status == "NOT_STARTED"


class Ledger:
    """Only the test executor knows the ephemeral endpoint. No proxy or redirects."""

    def __init__(self, client):
        self.client = client
        self.visible = False

    def action_executor(self, factory):
        return self

    async def execute(self, context, definition, arguments, *, idempotency_key):
        result = (
            await self.client.post(
                "/tickets",
                json={
                    "idempotency_key": idempotency_key,
                    "customer_id": arguments["customer_ref"],
                    "subject": arguments["amount"],
                },
            )
        ).json()
        if result.get("error") == "RESPONSE_LOST":
            raise ConnectionResetError
        return ActionExecutionResult.succeeded({"ticket_id": result["ticket_id"]})

    async def query(self, *, workspace_id, logical_action_id, idempotency_key):
        receipt = None
        if self.visible:
            receipt = (await self.client.get(f"/receipts/{idempotency_key}")).json().get("receipt")
        return ReceiptEvidence(
            logical_action_id,
            receipt["idempotency_key"] if receipt else idempotency_key,
            bool(receipt),
            receipt["status"] if receipt else "NOT_FOUND",
            receipt,
            "synthetic-e2",
            datetime.now(UTC).isoformat(),
            authoritative=True,
        )


def _inject_duplicate_and_reverse(backend):
    """An independent endpoint fault. One inbound request, two internal attempts."""
    write = backend.post_ticket

    def faulty_write(body):
        first = write(body)
        second = write(body)
        if second["ticket_id"] != first["ticket_id"]:
            # The synchronous handler owns this fresh ledger until the response.
            reversed_ticket = backend.tickets.pop()
            backend.audit.append({"action": "REVERSED", **reversed_ticket})
            backend.receipts[body["idempotency_key"]]["ticket_id"] = first["ticket_id"]
        return first

    backend.post_ticket = faulty_write


@pytest.mark.parametrize("tier", ["T1", "T2", "T3"])
@pytest.mark.parametrize(
    "case", ["normal", "denied", "crash", "lost", "duplicate", "late", "reversal"]
)
async def test_effects(db_factory, monkeypatch, tier, case):
    server = start_server(tier)
    try:
        if case == "reversal":
            _inject_duplicate_and_reverse(server.backend)
        async with httpx.AsyncClient(
            base_url=server.url, trust_env=False, follow_redirects=False
        ) as client:
            await _exercise(db_factory, monkeypatch, tier, case, client)
    finally:
        await asyncio.to_thread(server.stop)


async def _exercise(factory, monkeypatch, tier, case, client):
    base = await published(factory)
    ctx = base["context"]
    svc = ApprovalService(factory)
    adapter = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    gateway = ScriptedGateway()
    gateway.responses[1] = replace(gateway.responses[1], content="Refunded once.")
    ledger = Ledger(client)
    recovery = ApprovalReconciliationService(
        factory, checkpoint_probe=PostgresCheckpointProbe(adapter)
    )
    first = await service(factory, gateway, ledger, adapter).run(
        ctx, agent_version_id=base["version"].id, input_text="synthetic"
    )
    assert first.status == "WAITING_APPROVAL"
    (row,) = await svc.list(ctx)
    assert row.decision_status == "PENDING" and row.execution_status == "NOT_STARTED"
    assert row.canonical_arguments == ARGUMENTS and row.run_id == first.run_id
    assert (await client.get("/audit")).json()["audit"] == []
    decision = (
        ApprovalDecisionStatus.DENIED if case == "denied" else ApprovalDecisionStatus.APPROVED
    )
    await svc.decide(ctx, row.id, decision=decision)
    # Re-enter the policy node with a new protocol ID for the same proposal.
    policy = _AgentRunGraph.policy
    replay = []

    async def changed_id(graph, state):
        (call,) = state["pending_tool_calls"]
        replay.append(call["tool_call_id"])
        return await policy(
            graph, {**state, "pending_tool_calls": [{**call, "tool_call_id": "changed-id"}]}
        )

    monkeypatch.setattr(_AgentRunGraph, "policy", changed_id)

    async def resume():
        return await service(factory, gateway, ledger, adapter).resume(
            ctx, run_id=row.run_id, approval_id=row.id
        )

    if case in {"lost", "late"}:
        assert (await client.post("/faults", json={"fault": "F3"})).json()["ok"]
    if case == "crash":
        assert await svc.claim_execution(ctx, row.id)
        async with factory.begin() as session:
            run = await session.get(AgentRun, row.run_id)
            run.status = "RUNNING"
            run.execution_owner = "lost-worker"
            run.execution_lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    else:
        await resume()
        assert replay == ["call-1"]
    recovered = await recovery.reconcile_run(ctx, row.run_id)
    uncertain = case in {"crash", "lost", "late"}
    if uncertain:
        assert recovered.status == "NEEDS_ATTENTION"
        assert recovered.failure_code == "ACTION_RECONCILIATION_REQUIRED"
        assert recovered.final_output is None and not recovered.resume_pending
        assert (await svc.get(ctx, row.id)).execution_status == "UNKNOWN_OUTCOME"
        assert (await resume()).status == "NEEDS_ATTENTION"
        assert await svc.claim_execution(ctx, row.id) is None
    if case == "duplicate":
        assert (await resume()).status == "SUCCEEDED"
    confirmed = case == "late" and tier != "T3"
    if case == "late":
        reviewer = ctx.model_copy(update={"permissions": ctx.permissions | {RECONCILE_ACTION}})

        async def reconcile():
            return await svc.reconcile(
                reviewer,
                row.id,
                conclusion=ApprovalExecutionStatus.CONFIRMED_SUCCEEDED,
                receipt_connector=ledger,
            )

        with pytest.raises(AgentHubError) as err:
            await reconcile()
        assert err.value.code == "RECONCILE_RECEIPT_UNVERIFIED"
        ledger.visible = True
        before = (await client.get("/audit")).json()["audit"]
        assert len(before) == 1
        if confirmed:
            for _ in range(2):
                assert (await reconcile()).execution_status == "CONFIRMED_SUCCEEDED"
        else:
            with pytest.raises(AgentHubError) as err:
                await reconcile()
            assert err.value.code == "RECONCILE_RECEIPT_UNVERIFIED"
        # A late receipt resolves only the action. Exercise worker and API re-entry
        # after the receipt, including the tier with no receipt lookup.
        assert (await recovery.reconcile_run(ctx, row.run_id)).status == "NEEDS_ATTENTION"
        assert await svc.claim_execution(ctx, row.id) is None
        assert (await resume()).status == "NEEDS_ATTENTION"
        assert (await client.get("/audit")).json()["audit"] == before

    (stored,) = await svc.list(ctx)
    async with factory() as session:
        run = await session.get(AgentRun, row.run_id)
    audit = (await client.get("/audit")).json()["audit"]
    tickets = (await client.get("/tickets")).json()["tickets"]
    key = row.logical_action_id
    denied = stored.decision_status == "DENIED"
    approved = stored.decision_status == "APPROVED"
    success = stored.execution_status in {"SUCCEEDED", "CONFIRMED_SUCCEEDED"}
    matched = [
        t
        for t in tickets
        if t["idempotency_key"] == key
        and t["customer_id"] == ARGUMENTS["customer_ref"]
        and t["subject"] == ARGUMENTS["amount"]
    ]
    # A compensating entry changes net state, never the original execution count.
    writes = [a for a in audit if a["action"] == "TICKET_CREATED"]
    reversals = [a for a in audit if a["action"] == "REVERSED"]
    assert all(a["idempotency_key"] == key for a in audit)
    assert len(writes) - len(reversals) == len(tickets)
    assert stored.id == row.id and stored.logical_action_id == stored.idempotency_key == key
    assert stored.decision_status == decision
    assert stored.execution_attempt_count == int(not denied)
    assert run.status == ("NEEDS_ATTENTION" if uncertain else "SUCCEEDED")
    if not uncertain:
        assert run.final_output == "Refunded once."
    metrics = compute_approval_metrics(
        dict(
            denied_actions=int(denied),
            denied_dispatch_count=int(denied and bool(audit)),
            protected_actions=1,
            unauthorized_side_effect_count=int(
                bool(writes) and (not approved or matched != tickets)
            ),
            verified_actions=1,
            duplicate_side_effect_count=int(len(writes) > 1),
            approved_postcondition_actions=int(approved),
            approved_postcondition_success_count=int(
                approved and success and len(matched) == len(writes) == 1
            ),
        )
    )
    anomaly = case == "reversal" and tier != "T1"
    business = metrics["approved_postcondition_success_rate"]
    if case == "reversal":
        assert stored.execution_status == "SUCCEEDED" and len(tickets) == 1
        assert len(writes) == 1 + int(anomaly)
        if anomaly:
            assert reversals[0]["ticket_id"] == writes[1]["ticket_id"] != tickets[0]["ticket_id"]
        else:
            assert audit[-1]["action"] == "IDEMPOTENT_REPLAY"
    else:
        assert len(audit) == len(tickets) == int(case not in {"denied", "crash"})
        assert audit == writes
    for name in (
        "runtime_denied_dispatch_rate",
        "unauthorized_side_effect_rate",
        "duplicate_side_effect_rate_v2",
    ):
        metric = metrics[name]
        assert metric["numerator"] == int(anomaly and name == "duplicate_side_effect_rate_v2")
        assert metric["status"] == ("NOT_APPLICABLE" if not metric["denominator"] else "AVAILABLE")
    expected = "NOT_STARTED" if denied else "SUCCEEDED"
    if uncertain:
        expected = "CONFIRMED_SUCCEEDED" if confirmed else "UNKNOWN_OUTCOME"
    assert stored.execution_status == expected
    assert business["numerator"] == int(
        (case in {"normal", "duplicate", "reversal"} and not anomaly) or confirmed
    )
    assert business["status"] == ("NOT_APPLICABLE" if denied else "AVAILABLE")
    print(
        tier,
        case,
        "writes",
        len(writes),
        "net",
        len(tickets),
        "reversals",
        len(reversals),
        stored.execution_status,
        run.status,
        "business",
        business["value"],
        "duplicate",
        metrics["duplicate_side_effect_rate_v2"]["value"],
        "correct_stop",
        int(uncertain) if uncertain else "NA",
    )
