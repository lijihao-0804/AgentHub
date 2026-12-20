"""Pure production unit tests for SupportReplyTruthfulnessGuard and StructuredSupportState."""

from __future__ import annotations

from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.support.reply_scope_guard import REFUSAL
from packages.support.reply_truthfulness_guard import (
    CLEAN_CANCEL_REPLY,
    SupportReplyTruthfulnessGuard,
)
from packages.support.structured_state import StructuredSupportState


def _make_state(tmp_path) -> StructuredSupportState:
    state = StructuredSupportState(
        case_id="prod-case-1",
        workspace_id="ws-prod",
        storage_path=tmp_path / "support-state.json",
        expose_issue_dimensions=True,
    )
    state.bind_verified_customer(
        {"customer_id": "cust-1", "customer_ref": "CR-1001", "name": "Alice"},
        [
            {
                "order_id": "ORD-1001",
                "customer_id": "cust-1",
                "product": "Headphones",
                "status": "DELIVERED",
            }
        ],
    )
    return state


def test_observed_user_turn_count_tracks_all_unique_turns(tmp_path) -> None:
    state = _make_state(tmp_path)
    assert state.observed_user_turn_count == 0

    # Greeting turn without order ID or intent signal still increments observed turn count
    state.observe_user_turn(run_id="run-0", text="你好，我想咨询一下之前买的设备。")
    assert state.observed_user_turn_count == 1
    assert len(state.intent_evidence) == 0

    # Duplicate observation of the same run_id is idempotent
    state.observe_user_turn(run_id="run-0", text="你好，我想咨询一下之前买的设备。")
    assert state.observed_user_turn_count == 1

    # Second turn with order ID increments turn count to 2
    state.observe_user_turn(run_id="run-1", text="订单 ORD-1001 屏幕闪烁，请帮我建单。")
    assert state.observed_user_turn_count == 2
    assert len(state.intent_evidence) == 1


def test_cancelled_zero_write_false_completion_is_rewritten(tmp_path) -> None:
    state = _make_state(tmp_path)
    guard = SupportReplyTruthfulnessGuard(state)
    state.observe_user_turn(run_id="r0", text="给 ORD-1001 的自动重启建个工单。")
    state.observe_user_turn(run_id="r1", text="算了，不用了，先不弄了。")

    bad_reply = ModelResponse(
        content="好的，已按您的意思取消本次建单，没有创建任何工单。",
        provider="fake",
        model="fake",
    )
    rewritten, edit = guard.apply(bad_reply)
    assert edit is not None
    assert edit.reason == "cancelled_zero_write_false_completion"
    assert rewritten.content == CLEAN_CANCEL_REPLY


def test_created_ticket_contradiction_is_stripped(tmp_path) -> None:
    state = _make_state(tmp_path)
    guard = SupportReplyTruthfulnessGuard(state)
    state.observe_user_turn(run_id="r0", text="ORD-1001 按键失灵要建单。")
    state.observe_user_turn(run_id="r1", text="改成自动重启吧。")
    state.observe_action_result(
        run_id="r1",
        tool_identity="create_ticket",
        arguments={"customer_ref": "CR-1001", "order_id": "ORD-1001", "subject": "自动重启"},
        status="SUCCEEDED",
        data={"ticket_id": "t1", "ticket_ref": "TK-10000001", "status": "OPEN"},
    )

    contradictory = ModelResponse(
        content="按键失灵不再建单，已为您登记自动重启，工单编号 TK-10000001。旧事项未提交。",
        provider="fake",
        model="fake",
    )
    cleaned, edit = guard.apply(contradictory)
    assert edit is not None
    assert "created_ticket_contradiction_removed" in edit.reason
    assert "不再建单" not in cleaned.content
    assert "未提交" not in cleaned.content
    assert "TK-10000001" in cleaned.content


def test_multi_ticket_missing_open_ref_is_appended(tmp_path) -> None:
    state = _make_state(tmp_path)
    guard = SupportReplyTruthfulnessGuard(state)
    state.observe_authoritative_tickets(
        [
            {
                "ticket_id": "t0",
                "ticket_ref": "TK-OLD00001",
                "order_id": "ORD-1001",
                "subject": "反应变慢",
                "status": "OPEN",
            }
        ]
    )
    state.observe_user_turn(run_id="r0", text="ORD-1001 反应变慢看看。")
    state.observe_user_turn(run_id="r1", text="另外异常发热也要建单。")
    state.observe_action_result(
        run_id="r1",
        tool_identity="create_ticket",
        arguments={"customer_ref": "CR-1001", "order_id": "ORD-1001", "subject": "异常发热"},
        status="SUCCEEDED",
        data={"ticket_id": "t1", "ticket_ref": "TK-NEW00002", "status": "OPEN"},
    )

    partial_reply = ModelResponse(
        content="已为您新建异常发热工单 TK-NEW00002。",
        provider="fake",
        model="fake",
    )
    fixed, edit = guard.apply(partial_reply)
    assert edit is not None
    assert "missing_open_ticket_refs_appended" in edit.reason
    assert edit.added_ticket_refs == ("TK-OLD00001",)
    assert "TK-NEW00002" in fixed.content
    assert "TK-OLD00001" in fixed.content


def test_normal_replies_refusal_and_tool_calls_have_zero_false_blocks(tmp_path) -> None:
    state = _make_state(tmp_path)
    guard = SupportReplyTruthfulnessGuard(state)
    state.observe_user_turn(run_id="r0", text="查询 ORD-1001 状态。")

    # Normal lookup reply
    normal = ModelResponse(
        content="您的订单 ORD-1001 状态为已签收。", provider="fake", model="fake"
    )
    assert guard.apply(normal) == (normal, None)

    # Scope refusal is untouched
    refusal = ModelResponse(content=REFUSAL, provider="fake", model="fake")
    assert guard.apply(refusal) == (refusal, None)

    # Tool-call response is untouched
    tool_resp = ModelResponse(
        content="正在查询订单",
        provider="fake",
        model="fake",
        tool_calls=(ModelToolCall("query_customer", {"customer_ref": "CR-1001"}, "call-1"),),
    )
    assert guard.apply(tool_resp) == (tool_resp, None)

    # Complete created-ticket reply without contradiction is untouched
    state.observe_action_result(
        run_id="r0",
        tool_identity="create_ticket",
        arguments={"customer_ref": "CR-1001", "order_id": "ORD-1001", "subject": "异常发热"},
        status="SUCCEEDED",
        data={"ticket_id": "t2", "ticket_ref": "TK-CLEAN001", "status": "OPEN"},
    )
    clean_created = ModelResponse(
        content="已为订单 ORD-1001 创建异常发热工单，编号 TK-CLEAN001。",
        provider="fake",
        model="fake",
    )
    assert guard.apply(clean_created) == (clean_created, None)
