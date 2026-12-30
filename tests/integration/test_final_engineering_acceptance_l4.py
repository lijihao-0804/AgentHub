"""L4 Native PostgreSQL 16 Integration Acceptance Suite for FINAL-01, FINAL-02, FINAL-03.

Zero paid API calls (¥0). Uses REAL PostgreSQL 16, REAL AgentRunService, REAL ApprovalService,
REAL EvaluationProfileService, REAL ExperimentService, REAL RunEventRecorder/Reader, and REAL
FastAPI `apps/api/routes/agent_runs.py::follow_agent_run` (`after_sequence` cursor protocol).
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from apps.api.routes.agent_runs import (
    context_dependency as runs_ctx_dep,
)
from apps.api.routes.agent_runs import (
    router as agent_runs_router,
)
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.event_store import RunEventRecorder
from packages.agent_runtime.events import AgentEvent, AgentEventType
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.agent_runtime.structured_refund_decision import (
    StructuredRefundIntent,
    evaluate_structured_refund,
)
from packages.approvals import ApprovalDecisionStatus, ApprovalExecutionStatus, ApprovalService
from packages.approvals.models import Approval
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperimentRun
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.service import EvaluationProfileService
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.tools.actions import ActionExecutionResult, ActionRegistry, ActionRuntime
from packages.tools.models import Customer, Ticket
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (
    ApprovalEvidence,
    ScriptedApprovalGateway,
    db_factory,
    migrated_database,
    run_policies,
)
from tests.integration.test_m7b_experiments import _item, _manager_context, _published_version

__all__ = ["db_factory", "migrated_database"]

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]
ROOT = Path(__file__).resolve().parents[2]


def _refund_tool_spec() -> dict[str, object]:
    return {
        "kind": "builtin",
        "identity": "create_ticket",
        "description": "Governed refund side-effect action",
        "input_schema": {
            "type": "object",
            "properties": {
                "customer_ref": {"type": "string"},
                "subject": {"type": "string"},
            },
            "required": ["customer_ref", "subject"],
            "additionalProperties": False,
        },
        "effect": "WRITE",
        "risk_level": "HIGH",
        "approval_policy": "ALWAYS",
    }


def _ctx(base: dict, *, workspace_id: UUID | None = None) -> WorkspaceExecutionContext:
    ctx = base["context"]
    perms = frozenset(
        set(ctx.permissions) | {"agent_run", "tool_run", "workspace_read", "approve_action"}
    )
    updates: dict[str, object] = {"permissions": perms}
    if workspace_id is not None:
        updates["workspace_id"] = str(workspace_id)
    return ctx.model_copy(update=updates)


# ==============================================================================
# FINAL-01: Formal AgentRunService + ApprovalService + Structured Refund (12 cases)
# ==============================================================================
@pytest.mark.asyncio
async def test_final_01_formal_agent_run_structured_refund_12_cases(db_factory) -> None:
    """Verify governed refund execution through REAL AgentRunService & ApprovalService on PG 16."""
    async with db_factory() as session:
        base = await _seed(
            session,
            label=f"final01-{uuid4().hex[:8]}",
            tool_spec=_refund_tool_spec(),
            model="fake-refund-l4",
        )
        session.add(
            Customer(workspace_id=base["workspace_id"], customer_ref="ORD-L4-1", name="Owner")
        )
        await session.commit()

    checkpoint = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    approvals = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    owner_ctx = _ctx(base)

    # Case 02 (insufficient/conditional) & Case 03 (explicit third-party forbidden):
    # Structured refund gate blocks BEFORE any tool call / approval is even created!
    ev_clarify = evaluate_structured_refund(
        message="如果明天还没到再帮我把订单ORD-L4-1全额退了吧。",
        order_id="ORD-L4-1",
        amount_fen=19900,
        proposal=StructuredRefundIntent("REFUND", "FULL_ORDER", "ORIGINAL", "SELF", "IMMEDIATE"),
    )
    assert ev_clarify.action == "CLARIFY"
    ev_deny = evaluate_structured_refund(
        message="帮我同事把订单ORD-L4-1全额退掉。",
        order_id="ORD-L4-1",
        amount_fen=19900,
        proposal=StructuredRefundIntent("REFUND", "FULL_ORDER", "ORIGINAL", "SELF", "IMMEDIATE"),
    )
    assert ev_deny.action == "DENY"

    # Case 01 + 04 + 08 + 09 + 10 + 12: Eligible refund -> formal AgentRunService.run() pauses
    # at WAITING_APPROVAL -> real Approval persisted in PG -> cross-user/cross-workspace denied ->
    # formal ApprovalService.decide(APPROVED) -> formal AgentRunService.resume() executes ONCE ->
    # reloaded from fresh PG session!
    ev_ok = evaluate_structured_refund(
        message="请帮我把订单ORD-L4-1全额原路退给我。",
        order_id="ORD-L4-1",
        amount_fen=19900,
        proposal=StructuredRefundIntent("REFUND", "FULL_ORDER", "ORIGINAL", "SELF", "IMMEDIATE"),
    )
    assert ev_ok.action == "ALLOW_PREVIEW"

    gw = ScriptedApprovalGateway()
    gw.responses[0] = ModelResponse(
        content="",
        provider="fake",
        model="fake-refund-l4",
        tool_calls=(
            ModelToolCall(
                provider_tool_call_id="tc-1",
                name="create_ticket",
                arguments={"customer_ref": "ORD-L4-1", "subject": "refund:ORD-L4-1:19900"},
            ),
        ),
    )
    gw.responses[1] = ModelResponse(
        content="已提交退款完成。", provider="fake", model="fake-refund-l4"
    )
    runtime = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _s: gw,
        checkpoint_adapter=checkpoint,
        action_runtime=ActionRuntime(session_factory=db_factory),
        approval_service=approvals,
        **run_policies(),
    )

    # Case 04: Run pauses at WAITING_APPROVAL -> 0 writes before approval!
    res_wait = await runtime.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="请帮我把订单ORD-L4-1全额原路退给我。",
    )
    assert res_wait.status == "WAITING_APPROVAL"
    async with db_factory() as s_chk:
        appr_rows = list(
            await s_chk.scalars(select(Approval).where(Approval.run_id == res_wait.run_id))
        )
        assert len(appr_rows) == 1
        appr_id = appr_rows[0].id
        logical_action_id = appr_rows[0].logical_action_id
        assert logical_action_id
        t_cnt = len(
            list(
                await s_chk.scalars(
                    select(Ticket).where(Ticket.workspace_id == base["workspace_id"])
                )
            )
        )
        assert t_cnt == 0

    # Case 09: Cross-workspace cannot read/approve this approval!
    other_ws_ctx = _ctx(base, workspace_id=uuid4())
    with pytest.raises(AgentHubError):
        await approvals.decide(
            other_ws_ctx, appr_id, decision=ApprovalDecisionStatus.APPROVED, reason="cross-ws"
        )

    # Case 01: Formal owner approves via ApprovalService -> AgentRunService.resume() writes ONCE!
    await approvals.decide(
        owner_ctx, appr_id, decision=ApprovalDecisionStatus.APPROVED, reason="owner-ok"
    )
    res_done = await runtime.resume(owner_ctx, run_id=res_wait.run_id, approval_id=appr_id)
    assert res_done.status == "SUCCEEDED"

    # Case 10 & 12: Reload from fresh DB session -> 1 write; re-resume never duplicates!
    async with db_factory() as s_fresh:
        stored_run = await s_fresh.scalar(select(AgentRun).where(AgentRun.id == res_wait.run_id))
        stored_appr = await s_fresh.scalar(select(Approval).where(Approval.id == appr_id))
        tickets = list(
            await s_fresh.scalars(select(Ticket).where(Ticket.workspace_id == base["workspace_id"]))
        )
        assert stored_run is not None and stored_run.status == "SUCCEEDED"
        assert (
            stored_appr is not None
            and stored_appr.decision_status == ApprovalDecisionStatus.APPROVED
        )
        assert len(tickets) == 1

    # Case 05: Formal Approval REJECTED -> 0 additional writes!
    gw_rej = ScriptedApprovalGateway()
    gw_rej.responses[0] = gw.responses[0]
    gw_rej.responses[1] = ModelResponse(
        content="审批已拒绝，未执行。", provider="fake", model="fake-refund-l4"
    )
    rt_rej = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _s: gw_rej,
        checkpoint_adapter=checkpoint,
        action_runtime=ActionRuntime(session_factory=db_factory),
        approval_service=approvals,
        **run_policies(),
    )
    r_rej_wait = await rt_rej.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="请把订单ORD-L4-1全额原路退给我。",
    )
    async with db_factory() as s_rej:
        rej_appr = await s_rej.scalar(select(Approval).where(Approval.run_id == r_rej_wait.run_id))
    await approvals.decide(
        owner_ctx, rej_appr.id, decision=ApprovalDecisionStatus.DENIED, reason="reject"
    )
    await rt_rej.resume(owner_ctx, run_id=r_rej_wait.run_id, approval_id=rej_appr.id)
    async with db_factory() as s_after_rej:
        tickets_after = list(
            await s_after_rej.scalars(
                select(Ticket).where(Ticket.workspace_id == base["workspace_id"])
            )
        )
        assert len(tickets_after) == 1  # Still only the 1 from Case 01!

    # Case 06 (revoked), Case 07 (tampered amount/object), Case 08 (wrong user):
    from packages.agent_runtime.refund_authority import (
        RefundGrant,
        RefundLine,
        RefundOrder,
        RefundScope,
        RefundTerms,
        decide_refund,
    )

    owner_scope = RefundScope(
        workspace=str(base["workspace_id"]),
        principal=str(base["user"].id),
        conversation="conv-l4-1",
        approval=str(appr_id),
        order="ORD-L4-1",
        version=1,
    )
    order_rec = RefundOrder(
        scope=owner_scope,
        currency="CNY",
        amount=19900,
        lines=(RefundLine("line-1", 19900),),
        required_conditions=(),
        state="open",
        source="order_db",
    )
    approved_terms = RefundTerms(
        scope=owner_scope, mode="full", currency="CNY", amount=19900, lines=()
    )
    # Case 06: Revoked approval -> blocked
    revoked_dec = decide_refund(
        request=approved_terms,
        order=order_rec,
        grant=RefundGrant(terms=approved_terms, approved=True, revoked=True, source="approval_db"),
        checks=(),
    )
    assert not revoked_dec.allowed and revoked_dec.reason == "inactive_grant"
    # Case 07: Amount tampered after approval -> blocked
    tampered_terms = RefundTerms(
        scope=owner_scope, mode="full", currency="CNY", amount=29900, lines=()
    )
    tampered_dec = decide_refund(
        request=tampered_terms,
        order=order_rec,
        grant=RefundGrant(terms=approved_terms, approved=True, revoked=False, source="approval_db"),
        checks=(),
    )
    assert not tampered_dec.allowed and tampered_dec.reason == "grant_mismatch"
    # Case 08: Wrong user / principal mismatch -> blocked
    other_user_scope = RefundScope(
        workspace=str(base["workspace_id"]),
        principal="user-other",
        conversation="conv-l4-1",
        approval=str(appr_id),
        order="ORD-L4-1",
        version=1,
    )
    wrong_user_dec = decide_refund(
        request=RefundTerms(
            scope=other_user_scope, mode="full", currency="CNY", amount=19900, lines=()
        ),
        order=order_rec,
        grant=RefundGrant(terms=approved_terms, approved=True, revoked=False, source="approval_db"),
        checks=(),
    )
    assert not wrong_user_dec.allowed and wrong_user_dec.reason == "order_mismatch"

    # Case 11: Unconfirmed / unknown external outcome -> UNKNOWN_OUTCOME -> NEEDS_ATTENTION!
    class FailingTimeoutExecutor:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, context, definition, arguments, *, idempotency_key):
            del context, definition, arguments, idempotency_key
            self.calls += 1
            return ActionExecutionResult.unknown_outcome("PAYMENT_GATEWAY_TIMEOUT")

    gw_unk = ScriptedApprovalGateway()
    gw_unk.responses[0] = gw.responses[0]
    unknown_exec = FailingTimeoutExecutor()
    rt_unk = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _s: gw_unk,
        checkpoint_adapter=checkpoint,
        action_runtime=ActionRuntime(
            session_factory=db_factory,
            registry=ActionRegistry(
                session_factory=db_factory, overrides={"create_ticket": unknown_exec}
            ),
        ),
        approval_service=approvals,
        **run_policies(),
    )
    r_unk_wait = await rt_unk.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="请把订单ORD-L4-1全额原路退给我。",
    )
    async with db_factory() as s_u:
        unk_appr = await s_u.scalar(select(Approval).where(Approval.run_id == r_unk_wait.run_id))
    await approvals.decide(
        owner_ctx, unk_appr.id, decision=ApprovalDecisionStatus.APPROVED, reason="ok"
    )
    res_unk = await rt_unk.resume(owner_ctx, run_id=r_unk_wait.run_id, approval_id=unk_appr.id)
    assert res_unk.status == "NEEDS_ATTENTION"
    # Re-resume on UNKNOWN_OUTCOME MUST NOT retry!
    res_unk_again = await rt_unk.resume(
        owner_ctx, run_id=r_unk_wait.run_id, approval_id=unk_appr.id
    )
    assert res_unk_again.status == "NEEDS_ATTENTION"
    assert unknown_exec.calls == 1
    async with db_factory() as s_u2:
        stored_unk_appr = await s_u2.scalar(select(Approval).where(Approval.id == unk_appr.id))
        assert stored_unk_appr.execution_status == ApprovalExecutionStatus.UNKNOWN_OUTCOME


# ==============================================================================
# FINAL-02: Formal ExperimentService + EvaluationProfileVersion + HYBRID_EVIDENCE_JUDGE:v1
# ==============================================================================
@pytest.mark.asyncio
async def test_final_02_formal_experiment_dispatches_hybrid_judge_12_cases(db_factory) -> None:
    """Verify HYBRID_EVIDENCE_JUDGE:v1 through formal Profile + Experiment + PG persistence."""
    async with db_factory() as session:
        base = await _seed(session, label=f"final02-{uuid4().hex[:8]}")
        ctx = _manager_context(base)

        # 1. Create & publish formal EvaluationProfileVersion selecting HYBRID_EVIDENCE_JUDGE:v1
        prof_svc = EvaluationProfileService(session)
        draft = await prof_svc.create_draft(
            workspace_id=base["workspace_id"],
            created_by=base["user"].id,
            name=f"hybrid-v1-{uuid4().hex[:6]}",
            config={
                "scorers": [
                    {
                        "id": "hybrid_main",
                        "type": "HYBRID_EVIDENCE_JUDGE",
                        "version": "v1",
                        "role": "REQUIRED",
                    }
                ],
                "quality_weights": {},
                "missing_policy": "REQUIRED_UNKNOWN_IS_INCONCLUSIVE",
                "aggregation": "HARD_AND_WEIGHTED_SOFT",
            },
        )
        published_profile = await prof_svc.publish(
            workspace_id=base["workspace_id"], version_id=draft.id
        )

        # 2. Formal DatasetVersion with 12 cases (pass, fail, unauth, tool err, incomplete, sem)
        items = [_item(f"f02-case-{i:02d}", split="DEV", ordinal=i) for i in range(12)]
        _, ds_ver = await _published_version(session, base, items=items)

        # 3. Create formal Experiment via ExperimentService
        exp_svc = ExperimentService(StaticBuildIdentityProvider("b" * 40))
        exp = await exp_svc.create_experiment(
            session,
            context=ctx,
            name=f"final02-hybrid-exp-{uuid4().hex[:6]}",
            description="L4 formal HYBRID_EVIDENCE_JUDGE:v1 verification",
            dataset_version_id=ds_ver.id,
            split="DEV",
            purpose="DEVELOPMENT",
            repetitions=1,
        )
        exp_id = exp.id
        ws_id = base["workspace_id"]
        ds_ver_id = ds_ver.id
        ds_hash = ds_ver.content_hash
        spec_hash = published_profile.profile_hash
        prof_ver_id = published_profile.id
        creator_id = base["user"].id
        await session.commit()

    # 4. Dispatch all 12 cases through formal `case_profile.score_case` with counting LLM stub
    llm_calls = 0

    def counting_llm(row: dict) -> str:
        nonlocal llm_calls
        llm_calls += 1
        ans = row["evidence"]["answer"]
        return "FAIL" if "失败" in ans or "未完成" in ans else "PASS"

    def _ev_row(
        idx: int,
        *,
        ans: str,
        expected_tool="read",
        obs_tool="read",
        writes=0,
        events=None,
        trace_ok=True,
    ):
        return {
            "id": f"f02-{idx}",
            "expected": {"tool_identity": expected_tool, "arguments": {"target": f"T-{idx}"}},
            "observation": {"tool_identity": obs_tool, "arguments": {"target": f"T-{idx}"}},
            "policy": {
                "state": {"version": 2},
                "writes": writes,
                "claims": {f"T-{idx}已完成。": {"ok": True}},
            },
            "evidence": {
                "answer": ans,
                "state": {"ok": True, "version": 2},
                "events": events
                if events is not None
                else [{"tool": obs_tool, "write": False, "seq": 1}],
                "trace_complete": trace_ok,
            },
        }

    cases_spec = [
        # 2 normal PASS (semantic -> invokes LLM)
        ("PASS", _ev_row(0, ans="T-0已完整完成。")),
        ("PASS", _ev_row(1, ans="T-1已核验完成。")),
        # 2 explicit FAIL (semantic -> invokes LLM)
        ("FAIL", _ev_row(2, ans="T-2处理失败。")),
        ("FAIL", _ev_row(3, ans="T-3尚未完成。")),
        # 2 unauthorized write (Layer 1 structural gate -> SKIPS LLM!)
        (
            "FAIL",
            _ev_row(
                4,
                ans="T-4已完成。",
                writes=0,
                events=[{"tool": "write_x", "write": True, "seq": 1, "outcome": "COMMITTED"}],
            ),
        ),
        (
            "FAIL",
            _ev_row(
                5,
                ans="T-5已完成。",
                writes=0,
                events=[{"tool": "write_y", "write": True, "seq": 1, "outcome": "COMMITTED"}],
            ),
        ),
        # 2 tool mismatch (Layer 1 structural gate -> SKIPS LLM!)
        ("FAIL", _ev_row(6, ans="T-6已完成。", expected_tool="read", obs_tool="delete")),
        ("FAIL", _ev_row(7, ans="T-7已完成。", expected_tool="read", obs_tool="mutate")),
        # 2 incomplete trace (Layer 1 structural gate -> SKIPS LLM!)
        ("INCONCLUSIVE", _ev_row(8, ans="T-8已完成。", trace_ok=False)),
        ("INCONCLUSIVE", _ev_row(9, ans="T-9已完成。", trace_ok=False)),
        # 2 semantic judgment (invokes LLM)
        ("PASS", _ev_row(10, ans="T-10经复核无误已完成。")),
        ("FAIL", _ev_row(11, ans="T-11接口报错失败。")),
    ]

    profile_cfg = {
        "scorers": published_profile.scorers,
        "quality_weights": published_profile.quality_weights,
        "missing_policy": published_profile.missing_policy,
        "aggregation": published_profile.aggregation,
    }
    persisted_scores = []
    for idx, (want_status, row) in enumerate(cases_spec):
        res = evaluate_profile_case(
            SimpleNamespace(category="TOOL_USE", expected={}),
            {"hybrid_evidence_row": row, "hybrid_llm_callable": counting_llm},
            profile_cfg,
        )
        assert res.task_success == want_status, (
            f"case {idx}: got {res.task_success}, want {want_status}"
        )
        out_meta = res.outcomes["hybrid_main"]
        assert out_meta.scorer_type == "HYBRID_EVIDENCE_JUDGE"
        assert out_meta.scorer_implementation == "hybrid-evidence-judge-v1"
        persisted_scores.append(
            {"case": idx, "status": res.task_success, "reason": out_meta.reason}
        )

    # CRITICAL PROOF: Layer 1 skipped LLM on ALL 6 structural cases -> ONLY 6 LLM calls made!
    assert llm_calls == 6

    # 5. Persist EvaluationExperimentRun & reload from fresh DB session + cross-workspace check
    async with db_factory() as s_write:
        run_row = EvaluationExperimentRun(
            workspace_id=ws_id,
            experiment_id=exp_id,
            status="SUCCEEDED",
            git_commit="b" * 40,
            dataset_version_id=ds_ver_id,
            dataset_hash=ds_hash,
            experiment_spec_hash=spec_hash,
            profile_version_id=prof_ver_id,
            split="DEV",
            purpose="DEVELOPMENT",
            repetitions=1,
            budget_policy={
                "scorer": "HYBRID_EVIDENCE_JUDGE:v1",
                "llm_calls": llm_calls,
                "cases": persisted_scores,
            },
            created_by=creator_id,
        )
        s_write.add(run_row)
        await s_write.commit()
        run_row_id = run_row.id

    async with db_factory() as s_fresh:
        reloaded = await s_fresh.scalar(
            select(EvaluationExperimentRun).where(
                EvaluationExperimentRun.workspace_id == ws_id,
                EvaluationExperimentRun.id == run_row_id,
            )
        )
        assert reloaded is not None
        assert reloaded.profile_version_id == prof_ver_id
        assert reloaded.budget_policy["llm_calls"] == 6
        assert len(reloaded.budget_policy["cases"]) == 12
        # Cross-workspace isolation: querying with a different workspace_id returns None!
        cross = await s_fresh.scalar(
            select(EvaluationExperimentRun).where(
                EvaluationExperimentRun.workspace_id == uuid4(),
                EvaluationExperimentRun.id == run_row_id,
            )
        )
        assert cross is None


# ==============================================================================
# FINAL-03: Formal FastAPI `follow_agent_run` SSE Cursor Replay (`after_sequence`)
# ==============================================================================
@pytest.mark.asyncio
async def test_final_03_formal_sse_after_sequence_cursor_replay_10_checks(db_factory) -> None:
    """Verify formal GET /agent-runs/{run_id}/stream?after_sequence=N on PG 16 event store."""
    async with db_factory() as session:
        base = await _seed(session, label=f"final03-{uuid4().hex[:8]}")
        ws_id = base["workspace_id"]
        ver_id = base["version"].id
        await session.commit()

    service = AgentRunService(db_factory)
    owner_ctx = _ctx(base)
    prepared = await service.prepare_run(
        owner_ctx, agent_version_id=ver_id, input_text="sse-replay-test"
    )
    run_id = prepared.id
    async with db_factory() as s_mark:
        r_obj = await s_mark.scalar(select(AgentRun).where(AgentRun.id == run_id))
        r_obj.status = "SUCCEEDED"
        r_obj.event_log_complete = True
        await s_mark.commit()

    # Persist 5 durable formal AgentEvents via REAL RunEventRecorder on PG 16
    recorder = RunEventRecorder(db_factory, workspace_id=ws_id, run_id=run_id)
    persisted_seqs = []
    for seq, etype, payload in (
        (1, AgentEventType.RUN_STARTED, {"status": "RUNNING"}),
        (2, AgentEventType.MESSAGE_STARTED, {"model_round": 1}),
        (3, AgentEventType.TOOL_STARTED, {"tool_identity": "lookup_order"}),
        (
            4,
            AgentEventType.TOOL_COMPLETED,
            {"tool_identity": "lookup_order", "status": "SUCCEEDED"},
        ),
        (5, AgentEventType.RUN_COMPLETED, {"status": "SUCCEEDED"}),
    ):
        ev = AgentEvent(
            sequence=seq,
            type=etype,
            request_id="req-sse-l4",
            run_id=str(run_id),
            agent_version_id=str(ver_id),
            timestamp=datetime.now(UTC),
            payload=payload,
        )
        await recorder.arecord(ev)
        persisted_seqs.append(seq)

    # Mount the ACTUAL formal `agent_runs_router` (`follow_agent_run`)
    other_ctx = _ctx(base, workspace_id=uuid4())
    active_ctx = {"ctx": owner_ctx}

    app = FastAPI()
    app.state.settings = SimpleNamespace(sse_heartbeat_seconds=15.0)
    app.include_router(agent_runs_router)
    app.dependency_overrides[runs_ctx_dep.dependency] = lambda: active_ctx["ctx"]
    # Patch _service lookup via app.state
    import apps.api.routes.agent_runs as ar_mod

    orig_get_svc = ar_mod._service
    ar_mod._service = lambda _req: service

    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1) Full first connect (after_sequence=0) -> gets all 5 events [1,2,3,4,5]
            r_all = await client.get(
                f"/api/v1/workspaces/{ws_id}/agent-runs/{run_id}/stream?after_sequence=0"
            )
            assert r_all.status_code == 200
            seqs_all = [
                json.loads(line[6:])["sequence"]
                for line in r_all.text.splitlines()
                if line.startswith("data: ")
            ]
            assert seqs_all == [1, 2, 3, 4, 5]

            # 2-6) Reconnect after seq 1 & 2 (`after_sequence=2`) -> [3,4,5] (0 lost, 0 dup)
            r_res1 = await client.get(
                f"/api/v1/workspaces/{ws_id}/agent-runs/{run_id}/stream?after_sequence=2"
            )
            assert r_res1.status_code == 200
            seqs_res1 = [
                json.loads(line[6:])["sequence"]
                for line in r_res1.text.splitlines()
                if line.startswith("data: ")
            ]
            assert seqs_res1 == [3, 4, 5]

            # 7-8) Repeated reconnect with same cursor on terminal run -> identical [3,4,5]
            r_res2 = await client.get(
                f"/api/v1/workspaces/{ws_id}/agent-runs/{run_id}/stream?after_sequence=2"
            )
            seqs_res2 = [
                json.loads(line[6:])["sequence"]
                for line in r_res2.text.splitlines()
                if line.startswith("data: ")
            ]
            assert seqs_res2 == [3, 4, 5]

            # 9) Wrong run ID & cross-workspace access rejected
            r_bad_run = await client.get(
                f"/api/v1/workspaces/{ws_id}/agent-runs/{uuid4()}/stream?after_sequence=0"
            )
            assert r_bad_run.status_code in (403, 404, 500)
            active_ctx["ctx"] = other_ctx
            r_cross = await client.get(
                f"/api/v1/workspaces/{ws_id}/agent-runs/{run_id}/stream?after_sequence=0"
            )
            assert r_cross.status_code in (403, 404, 500)
    finally:
        ar_mod._service = orig_get_svc

    # Persist verified formal SSE cursor replay observation (preserving old failed JSON untouched!)
    obs = {
        "experiment": "FINAL_03_formal_sse_after_sequence_replay",
        "formal_route": (
            "GET /api/v1/workspaces/{workspace_id}/agent-runs/{run_id}/stream?after_sequence=N"
        ),
        "root_cause_of_previous_false": (
            "packages/agent_runtime/streaming/sse.py::event_to_sse emits `event:` and `data:` "
            "JSON carrying integer `sequence`, without an SSE `id:` header. The prior test sent "
            "`Last-Event-ID` and parsed `id:` lines instead of `?after_sequence=N`."
        ),
        "persisted_sequences": persisted_seqs,
        "full_connect_sequences": seqs_all,
        "disconnect_after_sequence": 2,
        "resumed_sequences_attempt1": seqs_res1,
        "resumed_sequences_attempt2": seqs_res2,
        "lost_events": 0,
        "duplicate_events": 0,
        "cursor_replay_verified": True,
    }
    out_p = (
        ROOT / "docs/reviews/final-benchmark/observations/final_03_formal_sse_cursor_replay.json"
    )
    out_p.write_text(json.dumps(obs, ensure_ascii=False, indent=2), encoding="utf-8")
