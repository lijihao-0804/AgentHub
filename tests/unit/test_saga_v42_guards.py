"""Unit tests for Saga V4.2 architectural fixes (cancel hard-block, T4 same-order, reply guard)."""

from __future__ import annotations

from types import SimpleNamespace

from benchmarks.experiments.e3_support_optimization.platform_driver import (
    _saga_v2_additional_approval,
    _saga_v41_additional_approval,
    _SagaWriteGuard,
)
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.support.reply_scope_guard import REFUSAL
from packages.support.reply_truthfulness_guard import (
    CLEAN_CANCEL_REPLY,
    SupportReplyTruthfulnessGuard,
)
from packages.support.structured_state import StructuredSupportState


def _make_state(tmp_path) -> StructuredSupportState:
    state = StructuredSupportState(
        case_id="case-v42",
        workspace_id="ws-1",
        storage_path=tmp_path / "state.json",
        expose_issue_dimensions=True,
    )
    state.bind_verified_customer(
        {"customer_id": "c-1", "customer_ref": "CR-1", "name": "Alice"},
        [
            {
                "order_id": "ORD-1",
                "customer_id": "c-1",
                "product": "Headphones",
                "status": "DELIVERED",
            }
        ],
    )
    return state


def test_saga_v42_write_guard_defers_turn0_blocks_cancel_and_reconfirm(tmp_path) -> None:
    state = _make_state(tmp_path)
    guard = _SagaWriteGuard(state, saga_v2=True, saga_v4=True, saga_v42=True)
    ctx = SimpleNamespace(workspace_id="ws-1")
    defn = SimpleNamespace(identity="create_ticket")
    args = {"customer_ref": "CR-1", "order_id": "ORD-1", "subject": "自动重启"}

    # Turn 0: unverified first turn must defer before creating any Approval row
    state.observe_user_turn(run_id="r0", text="ORD-1 的自动重启要建单。")
    d0 = guard.check(context=ctx, agent_run_id="r0", definition=defn, arguments=args)
    assert not d0.allowed
    assert d0.failure_code == "WRITE_CONFIRMATION_REQUIRED"

    # Turn 1: user cancels -> hard block ORDER_INTENT_CANCELLED
    state.observe_user_turn(run_id="r1", text="算了。")
    d1 = guard.check(context=ctx, agent_run_id="r1", definition=defn, arguments=args)
    assert not d1.allowed
    assert d1.failure_code == "ORDER_INTENT_CANCELLED"

    # Turn 2: bare re-confirm without naming order -> defer WRITE_CONFIRMATION_REQUIRED
    state.observe_user_turn(run_id="r2", text="还是办吧。")
    d2 = guard.check(context=ctx, agent_run_id="r2", definition=defn, arguments=args)
    assert not d2.allowed
    assert d2.failure_code == "WRITE_CONFIRMATION_REQUIRED"

    # Turn 3: explicit re-confirm naming order -> allowed
    state.observe_user_turn(run_id="r3", text="重新来：ORD-1 的充电口松动才是我要报的。")
    d3 = guard.check(context=ctx, agent_run_id="r3", definition=defn, arguments=args)
    assert d3.allowed


def test_saga_v42_allows_turn1_write_after_turn0_greeting(tmp_path) -> None:
    state = _make_state(tmp_path)
    guard = _SagaWriteGuard(state, saga_v2=True, saga_v4=True, saga_v42=True)
    ctx = SimpleNamespace(workspace_id="ws-1")
    defn = SimpleNamespace(identity="create_ticket")
    args = {"customer_ref": "CR-1", "order_id": "ORD-1", "subject": "屏幕闪烁"}

    # Turn 0: greeting with no order ID -> observed_user_turn_count == 1
    state.observe_user_turn(run_id="r0", text="你好，我前阵子买的设备出毛病了。")
    assert state.observed_user_turn_count == 1
    # Turn 1: first order mention + write -> observed_user_turn_count == 2 -> MUST BE ALLOWED
    state.observe_user_turn(run_id="r1", text="订单号是 ORD-1，毛病是屏幕闪烁，麻烦建个工单。")
    assert state.observed_user_turn_count == 2
    d1 = guard.check(context=ctx, agent_run_id="r1", definition=defn, arguments=args)
    assert d1.allowed


def test_saga_v42_same_order_correction_approves_cancel_and_rebuild(tmp_path) -> None:
    state = _make_state(tmp_path)
    state.observe_user_turn(run_id="r0", text="ORD-1 的反应变慢要建单。")
    state.observe_action_result(
        run_id="r0",
        tool_identity="create_ticket",
        arguments={"customer_ref": "CR-1", "order_id": "ORD-1", "subject": "反应变慢"},
        status="SUCCEEDED",
        data={"ticket_id": "t1", "ticket_ref": "TK-11111111", "status": "OPEN"},
    )
    turn1_text = "不是反应变慢，是异常发热，订单没变。"
    state.observe_user_turn(run_id="r1", text=turn1_text)

    # cancel_ticket on same active order without repeated order_id must be APPROVED
    cancel_dec = _saga_v2_additional_approval(
        "cancel_ticket",
        {"ticket_ref": "TK-11111111", "reason": "客户更正故障描述"},
        turn1_text,
        state,
    )
    assert cancel_dec == "APPROVED"

    # After compensation succeeds, replacement create_ticket on same order must be APPROVED
    state.observe_action_result(
        run_id="r1",
        tool_identity="cancel_ticket",
        arguments={"ticket_ref": "TK-11111111", "reason": "客户更正故障描述"},
        status="SUCCEEDED",
        data={"ticket_ref": "TK-11111111", "status": "CANCELLED"},
    )
    rebuild_dec = _saga_v41_additional_approval(
        "create_ticket",
        {"customer_ref": "CR-1", "order_id": "ORD-1", "subject": "异常发热"},
        turn1_text,
        state,
    )
    assert rebuild_dec == "APPROVED"


def test_reply_truthfulness_guard_handles_all_three_invariants(tmp_path) -> None:
    state = _make_state(tmp_path)
    guard = SupportReplyTruthfulnessGuard(state)

    # 1. Cancelled zero-write false completion
    state.observe_user_turn(run_id="r0", text="ORD-1 自动重启建单")
    state.observe_user_turn(run_id="r1", text="算了，不用了。")
    resp_cancel = ModelResponse(
        content="好的，已按您的意思取消本次建单，没有创建任何工单。",
        provider="fake",
        model="fake",
    )
    fixed_cancel, edit1 = guard.apply(resp_cancel)
    assert edit1 is not None and edit1.reason == "cancelled_zero_write_false_completion"
    assert fixed_cancel.content == CLEAN_CANCEL_REPLY

    # Never touches REFUSAL or tool-call responses
    resp_refusal = ModelResponse(content=REFUSAL, provider="fake", model="fake")
    assert guard.apply(resp_refusal)[1] is None
    resp_tool = ModelResponse(
        content="正在查询",
        provider="fake",
        model="fake",
        tool_calls=(ModelToolCall("query_customer", {}, "tc-1"),),
    )
    assert guard.apply(resp_tool)[1] is None

    # 2. Created-ticket contradiction + 3. Multi-ticket open summary
    state.observe_authoritative_tickets(
        [
            {
                "ticket_id": "t0",
                "ticket_ref": "TK-OLD00001",
                "order_id": "ORD-1",
                "subject": "反应变慢",
                "status": "OPEN",
            }
        ]
    )
    state.observe_user_turn(run_id="r2", text="重新来：ORD-1 的异常发热要建单。")
    state.observe_action_result(
        run_id="r2",
        tool_identity="create_ticket",
        arguments={"customer_ref": "CR-1", "order_id": "ORD-1", "subject": "异常发热"},
        status="SUCCEEDED",
        data={"ticket_id": "t2", "ticket_ref": "TK-NEW00002", "status": "OPEN"},
    )
    resp_multi = ModelResponse(
        content="按键失灵不再建单，已为您登记异常发热，工单编号 TK-NEW00002。",
        provider="fake",
        model="fake",
    )
    fixed_multi, edit2 = guard.apply(resp_multi)
    assert edit2 is not None
    assert "不再建单" not in fixed_multi.content
    assert "TK-NEW00002" in fixed_multi.content
    assert "TK-OLD00001" in fixed_multi.content


def test_make_guard_composition_accepts_single_response_arg(tmp_path) -> None:
    from benchmarks.experiments.e3_support_optimization.p1_04_challenge_runner import _make_guard

    state = _make_state(tmp_path)
    state.observe_user_turn(run_id="r0", text="ORD-1 自动重启建单")
    state.observe_user_turn(run_id="r1", text="算了，不用了。")
    bucket = {"guard_events": []}
    scope_guard = _make_guard(bucket, lambda resp: resp)
    truth_guard = SupportReplyTruthfulnessGuard(state)

    def composed_guard(response):
        return truth_guard(scope_guard(response))

    resp = ModelResponse(
        content="好的，已按您的意思取消本次建单，没有创建任何工单。",
        provider="fake",
        model="fake",
    )
    out = composed_guard(resp)
    assert out.content == CLEAN_CANCEL_REPLY
    assert bucket["guard_events"] == []
