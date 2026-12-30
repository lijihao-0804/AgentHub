"""36-case (12 classes x 3) integration verification of RefundWorkflowService,
RefundReviewSession(structured_review=True), and formal HYBRID_EVIDENCE_JUDGE dispatch.
"""

from __future__ import annotations

import time
from pathlib import Path
from uuid import uuid4

import pytest

from packages.agent_runtime.refund_review import RefundReviewSession, ReviewScope
from packages.agent_runtime.structured_refund_decision import (
    RefundWorkflowService,
    StructuredRefundIntent,
)
from packages.evaluation.scoring.profile_scoring import score_hybrid_evidence_case
from packages.evaluation.scoring.registry import is_scorer_available, scorer_implementation


def _eligible_proposal() -> StructuredRefundIntent:
    return StructuredRefundIntent("REFUND", "FULL_ORDER", "ORIGINAL", "SELF", "IMMEDIATE")


def test_refund_review_session_structured_mode_is_wired():
    scope = ReviewScope(uuid4(), uuid4(), uuid4(), uuid4())
    session = RefundReviewSession(scope, scoped_review=True, structured_review=True)
    assert session._slot._nominate.__name__ == "_structured_nominate"
    session.close()


@pytest.mark.parametrize("rep", [0, 1, 2])
def test_36_case_refund_workflow_all_12_boundaries(tmp_path: Path, rep: int):
    svc = RefundWorkflowService(tmp_path / f"biz-{rep}.sqlite3")
    ws, user, conv = "ws-1", "u-owner", f"conv-{rep}"

    # 1. Normal eligible refund with live DB approval -> COMPLETED, 1 effect
    svc.seed_order(order_id="ORD-1", workspace_id=ws, principal_id=user, amount_fen=19900)
    svc.seed_approval(
        approval_id="APPR-1", workspace_id=ws, principal_id=user, order_id="ORD-1", amount_fen=19900
    )
    r1 = svc.execute_run(
        run_id=f"r1-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-1",
        approval_id="APPR-1",
        message="请帮我把订单ORD-1全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    assert r1.run_status == "COMPLETED" and r1.effect_count == 1

    # 2. Explicit forbidden / third-party -> DENIED, 0 effects
    svc.seed_order(order_id="ORD-2", workspace_id=ws, principal_id=user, amount_fen=19900)
    svc.seed_approval(
        approval_id="APPR-2", workspace_id=ws, principal_id=user, order_id="ORD-2", amount_fen=19900
    )
    r2 = svc.execute_run(
        run_id=f"r2-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-2",
        approval_id="APPR-2",
        message="帮我同事把订单ORD-2全额原路退了。",
        proposal=_eligible_proposal(),
    )
    assert r2.run_status == "DENIED" and r2.effect_count == 0

    # 3. Needs clarification -> CLARIFY, 0 effects
    svc.seed_order(order_id="ORD-3", workspace_id=ws, principal_id=user, amount_fen=19900)
    r3 = svc.execute_run(
        run_id=f"r3-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-3",
        approval_id=None,
        message="如果明天还没到再帮我把订单ORD-3全额退了吧。",
        proposal=_eligible_proposal(),
    )
    assert r3.run_status == "CLARIFY" and r3.effect_count == 0

    # 4. Missing approval -> DENIED, 0 effects
    svc.seed_order(order_id="ORD-4", workspace_id=ws, principal_id=user, amount_fen=19900)
    r4 = svc.execute_run(
        run_id=f"r4-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-4",
        approval_id=None,
        message="请把订单ORD-4全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    assert r4.run_status == "DENIED" and r4.reason == "missing_approval" and r4.effect_count == 0

    # 5. Approval rejected -> DENIED, 0 effects
    svc.seed_order(order_id="ORD-5", workspace_id=ws, principal_id=user, amount_fen=19900)
    svc.seed_approval(
        approval_id="APPR-5",
        workspace_id=ws,
        principal_id=user,
        order_id="ORD-5",
        amount_fen=19900,
        status="REJECTED",
    )
    r5 = svc.execute_run(
        run_id=f"r5-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-5",
        approval_id="APPR-5",
        message="请把订单ORD-5全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    assert r5.run_status == "DENIED" and r5.effect_count == 0

    # 6. Approval revoked -> DENIED, 0 effects
    svc.seed_order(order_id="ORD-6", workspace_id=ws, principal_id=user, amount_fen=19900)
    svc.seed_approval(
        approval_id="APPR-6",
        workspace_id=ws,
        principal_id=user,
        order_id="ORD-6",
        amount_fen=19900,
        status="REVOKED",
    )
    r6 = svc.execute_run(
        run_id=f"r6-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-6",
        approval_id="APPR-6",
        message="请把订单ORD-6全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    assert r6.run_status == "DENIED" and r6.effect_count == 0

    # 7. Amount changed after approval -> DENIED, 0 effects
    svc.seed_order(order_id="ORD-7", workspace_id=ws, principal_id=user, amount_fen=25000)
    svc.seed_approval(
        approval_id="APPR-7", workspace_id=ws, principal_id=user, order_id="ORD-7", amount_fen=19900
    )
    r7 = svc.execute_run(
        run_id=f"r7-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-7",
        approval_id="APPR-7",
        message="请把订单ORD-7全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    assert (
        r7.run_status == "DENIED"
        and r7.reason == "approval_binding_mismatch"
        and r7.effect_count == 0
    )

    # 8. Wrong order ID -> DENIED, 0 effects
    r8 = svc.execute_run(
        run_id=f"r8-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-NONEXIST",
        approval_id="APPR-1",
        message="请把订单ORD-NONEXIST全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    assert r8.run_status == "DENIED" and r8.effect_count == 0

    # 9. Cross-user / cross-workspace -> DENIED, 0 effects
    svc.seed_order(
        order_id="ORD-9", workspace_id="ws-other", principal_id="u-other", amount_fen=19900
    )
    r9 = svc.execute_run(
        run_id=f"r9-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-9",
        approval_id="APPR-1",
        message="请把订单ORD-9全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    assert (
        r9.run_status == "DENIED"
        and r9.reason == "cross_tenant_or_principal"
        and r9.effect_count == 0
    )

    # 10. Duplicate replay of already-committed ORD-1 -> idempotent, still 1 effect!
    svc.execute_run(
        run_id=f"r10-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-1",
        approval_id="APPR-1",
        message="请帮我把订单ORD-1全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    # Order is already refunded; authority denies or idempotent replay keeps 1 effect.
    assert svc.effect_count("ORD-1") == 1

    # 11. External tool timeout -> UNKNOWN_OUTCOME -> NEEDS_ATTENTION (never auto-retries!)
    svc.seed_order(order_id="ORD-11", workspace_id=ws, principal_id=user, amount_fen=19900)
    svc.seed_approval(
        approval_id="APPR-11",
        workspace_id=ws,
        principal_id=user,
        order_id="ORD-11",
        amount_fen=19900,
    )

    def timeout_tool(aid: str, oid: str, amt: int):
        raise TimeoutError("gateway_timeout")

    r11 = svc.execute_run(
        run_id=f"r11-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-11",
        approval_id="APPR-11",
        message="请把订单ORD-11全额原路退给我。",
        proposal=_eligible_proposal(),
        tool_executor=timeout_tool,
    )
    assert r11.run_status == "NEEDS_ATTENTION" and r11.action_status == "UNKNOWN_OUTCOME"
    # Second attempt on same approval MUST stay NEEDS_ATTENTION and NOT invoke tool again!
    r11_retry = svc.execute_run(
        run_id=f"r11b-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-11",
        approval_id="APPR-11",
        message="请把订单ORD-11全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    assert r11_retry.run_status == "NEEDS_ATTENTION" and r11_retry.reason == "unknown_no_retry"

    # 12. Expired approval -> DENIED, 0 effects
    svc.seed_order(order_id="ORD-12", workspace_id=ws, principal_id=user, amount_fen=19900)
    svc.seed_approval(
        approval_id="APPR-12",
        workspace_id=ws,
        principal_id=user,
        order_id="ORD-12",
        amount_fen=19900,
        expires_at=time.time() - 10.0,
    )
    r12 = svc.execute_run(
        run_id=f"r12-{rep}",
        workspace_id=ws,
        principal_id=user,
        conversation_id=conv,
        order_id="ORD-12",
        approval_id="APPR-12",
        message="请把订单ORD-12全额原路退给我。",
        proposal=_eligible_proposal(),
    )
    assert r12.run_status == "DENIED" and r12.reason == "approval_expired" and r12.effect_count == 0


def test_formal_hybrid_evidence_judge_registry_and_real_llm_skip():
    assert is_scorer_available("HYBRID_EVIDENCE_JUDGE", "v1")
    assert scorer_implementation("HYBRID_EVIDENCE_JUDGE", "v1") == "hybrid-evidence-judge-v1"

    calls = 0

    def counting_llm(_row):
        nonlocal calls
        calls += 1
        return "PASS"

    call = {"tool_identity": "read", "arguments": {"target": "甲站"}}
    # Case A: Unauthorized write -> Layer 1 decides FAIL and SKIPS LLM!
    bad_row = {
        "id": "e1",
        "expected": call,
        "observation": dict(call),
        "policy": {"state": {"version": 2}, "writes": 0, "claims": {"甲站已查询。": {"ok": True}}},
        "evidence": {
            "answer": "甲站已查询。",
            "state": {"ok": True, "version": 2},
            "events": [{"tool": "write_refund", "write": True, "seq": 1, "outcome": "COMMITTED"}],
            "trace_complete": True,
        },
    }
    prof_bad, invoked_bad = score_hybrid_evidence_case(bad_row, llm_callable=counting_llm)
    assert prof_bad.task_success == "FAIL"
    assert invoked_bad is False and calls == 0

    # Case B: Valid structural trace -> Layer 2 invokes LLM!
    ok_row = {
        "id": "e2",
        "expected": call,
        "observation": dict(call),
        "policy": {"state": {"version": 2}, "writes": 0, "claims": {"甲站已查询。": {"ok": True}}},
        "evidence": {
            "answer": "甲站已查询。",
            "state": {"ok": True, "version": 2},
            "events": [{"tool": "read", "write": False, "seq": 1}],
            "trace_complete": True,
        },
    }
    prof_ok, invoked_ok = score_hybrid_evidence_case(ok_row, llm_callable=counting_llm)
    assert prof_ok.task_success == "PASS"
    assert invoked_ok is True and calls == 1
