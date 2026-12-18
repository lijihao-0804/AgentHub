from __future__ import annotations

import hashlib
import json

import pytest

from packages.support.structured_state import (
    MODEL_STATE_CLOSING_MARKER,
    MODEL_STATE_MARKER,
    STATE_SCHEMA_VERSION,
    StructuredSupportState,
    SupportOrder,
    SupportStateIdentityError,
    VerifiedCustomer,
)

CUSTOMER = VerifiedCustomer("cust-1", "CR-1001", "林安")
ORDERS = (
    SupportOrder("ORD-1001", "cust-1", "路由器", "2026-10-08"),
    SupportOrder("ORD-2002", "cust-1", "路由器", "2026-11-03"),
)


def _state(*, storage_path=None) -> StructuredSupportState:
    state = StructuredSupportState(
        case_id="case-1",
        workspace_id="workspace-1",
        storage_path=storage_path,
    )
    state.bind_verified_customer(CUSTOMER, ORDERS)
    return state


def test_state_is_persisted_case_scoped_and_never_stores_raw_user_text(tmp_path) -> None:
    state = StructuredSupportState.open(
        tmp_path / "support_state.json",
        case_id="case-1",
        workspace_id="workspace-1",
    )
    state.bind_verified_customer(CUSTOMER, ORDERS)
    text = "取消订单 ORD-2002，只处理 ORD-1001。我的隐藏口令是 zeta"

    assert state.observe_user_turn(run_id="run-1", text=text) is True
    assert state.observe_user_turn(run_id="run-1", text=text) is False
    assert state.intent_status("ORD-1001") == "ACTIVE"
    assert state.intent_status("ORD-2002") == "CANCELLED"

    reopened = StructuredSupportState.open(
        tmp_path / "support_state.json",
        case_id="case-1",
        workspace_id="workspace-1",
    )
    assert reopened.state_version == state.state_version
    assert reopened.intent_status("ORD-1001") == "ACTIVE"
    assert reopened.intent_status("ORD-2002") == "CANCELLED"
    assert len(reopened.to_dict()["intent_evidence"]) == 1
    assert (
        reopened.to_dict()["intent_evidence"][0]["text_sha256"]
        == hashlib.sha256(text.encode("utf-8")).hexdigest()
    )
    persisted = (tmp_path / "support_state.json").read_text(encoding="utf-8")
    prompt = reopened.render_system_message()
    assert prompt is not None
    assert "zeta" not in persisted
    assert "zeta" not in prompt.content
    assert "ORD-1001" in prompt.content
    assert prompt.content.count(MODEL_STATE_MARKER) == 1
    assert prompt.content.count(MODEL_STATE_CLOSING_MARKER) == 1
    framed = (
        prompt.content.split(MODEL_STATE_MARKER, 1)[1]
        .split(MODEL_STATE_CLOSING_MARKER, 1)[0]
        .strip()
    )
    payload = json.loads(framed.splitlines()[-1])
    assert set(payload) == {
        "verified_customer",
        "known_orders",
        "existing_tickets",
        "active_order_intents",
        "cancelled_intents",
        "superseded_intents",
        "created_tickets",
    }

    with pytest.raises(SupportStateIdentityError):
        StructuredSupportState.open(
            tmp_path / "support_state.json",
            case_id="case-2",
            workspace_id="workspace-1",
        )
    with pytest.raises(SupportStateIdentityError):
        StructuredSupportState.open(
            tmp_path / "support_state.json",
            case_id="case-1",
            workspace_id="workspace-2",
        )


def test_intent_updates_cover_replacement_reconfirmation_and_same_order_additions() -> None:
    state = _state()
    state.observe_user_turn(run_id="turn-1", text="先给 ORD-1001 建单。")
    assert state.intent_status("ORD-1001") == "ACTIVE"

    state.observe_user_turn(
        run_id="turn-2",
        text="不对，换成 ORD-2002 的电源问题，不要 ORD-1001 了。",
    )
    assert state.intent_status("ORD-1001") == "CANCELLED"
    assert state.intent_status("ORD-2002") == "ACTIVE"

    state.observe_user_turn(
        run_id="turn-3",
        text="还是按最开始的 ORD-1001 来吧，刚才那个取消。",
    )
    assert state.intent_status("ORD-1001") == "ACTIVE"
    assert state.intent_status("ORD-2002") == "CANCELLED"

    state.observe_user_turn(
        run_id="turn-4",
        text="同一个订单还有充电口松动，也一起建一个工单。",
    )
    assert state.intent_status("ORD-1001") == "ACTIVE"
    assert state.intent_status("ORD-2002") == "CANCELLED"

    state.observe_user_turn(run_id="turn-5", text="只处理 ORD-2002，其他不要。")
    assert state.intent_status("ORD-1001") == "CANCELLED"
    assert state.intent_status("ORD-2002") == "ACTIVE"


def test_explicit_negation_supersedes_without_reactivating_the_excluded_order() -> None:
    state = _state()
    state.observe_user_turn(run_id="turn-1", text="给 ORD-1001 建单。")
    state.observe_user_turn(
        run_id="turn-2",
        text="不对，不是 ORD-1001，是 ORD-2002 的问题。",
    )

    assert state.intent_status("ORD-1001") == "SUPERSEDED"
    assert state.intent_status("ORD-2002") == "ACTIVE"


def test_observations_accept_only_verified_own_rows_and_record_successful_actions() -> None:
    state = _state()
    state.observe_tool_result(
        run_id="run-1",
        tool_identity="query_customer",
        arguments={"customer_ref": "CR-1001"},
        status="success",
        data={
            "customer_ref": "CR-1001",
            "orders": [
                ORDERS[0].to_dict(),
                ORDERS[1].to_dict(),
                {
                    "order_id": "ORD-FOREIGN",
                    "customer_id": "cust-2",
                    "product": "不属于当前客户",
                },
            ],
            "tickets": [
                {
                    "ticket_id": "tkt-own",
                    "ticket_ref": "TK-OWN1",
                    "customer_id": "cust-1",
                    "order_id": "ORD-1001",
                    "status": "OPEN",
                },
                {
                    "ticket_id": "tkt-foreign",
                    "ticket_ref": "TK-FRGN",
                    "customer_id": "cust-2",
                    "order_id": "ORD-FOREIGN",
                    "status": "OPEN",
                },
            ],
        },
    )
    assert {order.order_id for order in state.known_orders} == {"ORD-1001", "ORD-2002"}
    assert {ticket.key for ticket in state.existing_tickets} == {"tkt-own"}

    assert not state.observe_action_result(
        run_id="run-1",
        tool_identity="create_ticket",
        arguments={"customer_ref": "CR-1001", "order_id": "ORD-1001", "subject": "x"},
        status="success",
        data={
            "ticket_id": "tkt-2",
            "ticket_ref": "TK-0002",
            "customer_id": "cust-2",
            "customer_ref": "CR-1001",
        },
    )
    assert state.created_tickets == ()

    assert state.observe_action_result(
        run_id="run-1",
        tool_identity="create_ticket",
        arguments={"customer_ref": "CR-1001", "order_id": "ORD-1001", "subject": "无法开机"},
        status="SUCCEEDED",
        data={
            "ticket_id": "tkt-1",
            "ticket_ref": "TK-0001",
            "customer_id": "cust-1",
            "customer_ref": "CR-1001",
            "status": "OPEN",
        },
    )
    assert [ticket.key for ticket in state.created_tickets] == ["tkt-1"]
    assert not state.observe_action_result(
        run_id="run-1",
        tool_identity="create_ticket",
        arguments={"customer_ref": "CR-1001", "order_id": "ORD-1001", "subject": "无法开机"},
        status="success",
        data={"ticket_id": "tkt-1", "ticket_ref": "TK-0001", "customer_id": "cust-1"},
    )
    prompt = state.render_system_message()
    assert prompt is not None
    assert prompt.surfaced_counts["created_tickets"] == 1
    assert "TK-0001" in prompt.content


def test_model_context_labels_each_distinct_ticket_issue_summary():
    state = _state()
    cases = (
        ("TK-0001", "无法开机"),
        ("TK-0002", "连接中断"),
    )
    for index, (ticket_ref, subject) in enumerate(cases):
        assert state.observe_action_result(
            run_id=f"run-{index}",
            tool_identity="create_ticket",
            arguments={"customer_ref": "CR-1001", "order_id": "ORD-1001", "subject": subject},
            status="SUCCEEDED",
            data={
                "ticket_id": f"ticket-{index}",
                "ticket_ref": ticket_ref,
                "customer_id": "cust-1",
                "customer_ref": "CR-1001",
                "status": "OPEN",
            },
        )
    prompt = state.render_system_message()
    assert prompt is not None
    payload = json.loads(prompt.content.splitlines()[2])
    tickets = payload["created_tickets"]
    assert len(tickets) == 2
    assert [(row["ticket_ref"], row["issue_summary"]) for row in tickets] == list(cases)
    assert [row["subject"] for row in tickets] == ["无法开机", "连接中断"]


def test_guard_decision_evidence_is_safe_persisted_and_reopened(tmp_path) -> None:
    state = StructuredSupportState.open(
        tmp_path / "support_state.json",
        case_id="case-1",
        workspace_id="workspace-1",
    )
    state.bind_verified_customer(CUSTOMER, ORDERS)
    state.record_guard_decision(
        run_id="run-1",
        approval_id="approval-1",
        tool_identity="create_ticket",
        order_id="ORD-2002",
        allowed=False,
        failure_code="ORDER_INTENT_CANCELLED",
        cause="intent_cancelled",
        intent_status="CANCELLED",
    )
    reopened = StructuredSupportState.open(
        tmp_path / "support_state.json",
        case_id="case-1",
        workspace_id="workspace-1",
    )
    assert reopened.to_dict()["schema_version"] == STATE_SCHEMA_VERSION
    evidence = reopened.guard_decisions[0].to_dict()
    assert evidence == {
        "run_id": "run-1",
        "approval_id": "approval-1",
        "tool_identity": "create_ticket",
        "order_id": "ORD-2002",
        "allowed": False,
        "failure_code": "ORDER_INTENT_CANCELLED",
        "cause": "intent_cancelled",
        "intent_status": "CANCELLED",
        "state_version": 2,
    }


def test_compensation_updates_only_current_session_created_ticket(tmp_path) -> None:
    state = _state(storage_path=tmp_path / "state.json")
    state.observe_authoritative_tickets(
        [
            {
                "ticket_id": "historical",
                "ticket_ref": "TK-HISTORY1",
                "customer_id": "cust-1",
                "order_id": "ORD-1001",
                "subject": "旧工单",
                "status": "OPEN",
            }
        ]
    )
    state.observe_action_result(
        run_id="run-1",
        tool_identity="create_ticket",
        arguments={"customer_ref": "CR-1001", "order_id": "ORD-2002", "subject": "新故障"},
        status="SUCCEEDED",
        data={
            "ticket_id": "created",
            "ticket_ref": "TK-CREATED1",
            "customer_id": "cust-1",
            "customer_ref": "CR-1001",
            "status": "OPEN",
        },
    )
    assert state.observe_action_result(
        run_id="run-2",
        tool_identity="cancel_ticket",
        arguments={"ticket_ref": "TK-CREATED1", "reason": "客户更改订单"},
        status="SUCCEEDED",
        data={"ticket_id": "created", "ticket_ref": "TK-CREATED1", "status": "CANCELLED"},
    )
    assert {ticket.ticket_ref: ticket.status for ticket in state.created_tickets} == {
        "TK-CREATED1": "CANCELLED"
    }
    assert {ticket.ticket_ref: ticket.status for ticket in state.existing_tickets}[
        "TK-HISTORY1"
    ] == "OPEN"
