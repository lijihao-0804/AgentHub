"""Case-scoped integration tests for E3's isolated persisted order fixture."""

from __future__ import annotations

import sqlite3

import pytest

from benchmarks.experiments.e3_support_optimization.persisted_order_fixture import (
    ApprovalContractError,
    E3SupportFixtureStore,
    OrderOwnershipError,
)


def _seed(store: E3SupportFixtureStore) -> None:
    store.seed_fixture(
        customers=[
            {
                "customer_id": "customer-own",
                "customer_ref": "CR-OWN",
                "name": "Fixture Owner",
                "email": "owner@example.test",
            },
            {
                "customer_id": "customer-other",
                "customer_ref": "CR-OTHER",
                "name": "Other Fixture",
                "email": "other@example.test",
            },
        ],
        orders=[
            {
                "order_id": "ORD-OWN",
                "customer_id": "customer-own",
                "product": "Headphones",
                "status": "SHIPPED",
                "ordered_at": "2026-12-01",
            },
            {
                "order_id": "ORD-OTHER",
                "customer_id": "customer-other",
                "product": "Keyboard",
                "status": "DELIVERED",
                "ordered_at": "2026-12-02",
            },
        ],
    )


def _approval_arguments(order_id: str = "ORD-OWN") -> dict[str, str]:
    return {
        "customer_ref": "CR-OWN",
        "subject": "Headphones intermittent audio",
        "order_id": order_id,
    }


def _record_approval(store: E3SupportFixtureStore, order_id: str = "ORD-OWN") -> None:
    store.record_approval(
        approval_id="native-approval-1",
        run_id="case-run-1",
        decision_status="APPROVED",
        canonical_arguments=_approval_arguments(order_id),
        decided_at="2026-12-17T00:00:00+00:00",
    )


def test_persisted_write_reopen_and_exact_approval_replay(tmp_path):
    case_directory = tmp_path / "case-001"
    store = E3SupportFixtureStore.create(case_directory)
    _seed(store)
    before = store.snapshot()

    assert store.read_customer_scope(customer_ref="CR-OWN")["orders"] == [
        {
            "order_id": "ORD-OWN",
            "customer_id": "customer-own",
            "product": "Headphones",
            "status": "SHIPPED",
            "ordered_at": "2026-12-01",
        }
    ]
    with pytest.raises(OrderOwnershipError, match="ORDER_NOT_FOUND_FOR_CUSTOMER"):
        store.get_order(customer_ref="CR-OWN", order_id="ORD-OTHER")

    _record_approval(store)
    _record_approval(store)
    first = store.create_ticket_after_approval(
        approval_id="native-approval-1", **_approval_arguments()
    )
    reopened = E3SupportFixtureStore.reopen(case_directory)
    replay = reopened.create_ticket_after_approval(
        approval_id="native-approval-1", **_approval_arguments()
    )
    after = reopened.snapshot()
    projection = reopened.capture_projection(
        before_snapshot=before,
        run_id="case-run-1",
        final_reply=f"已创建工单 {first['ticket_ref']}。",
    )

    assert replay == first
    assert len(after["tickets"]) == 1
    assert after["tickets"][0]["order_id"] == "ORD-OWN"
    assert after["tickets"][0]["approval_id"] == "native-approval-1"
    assert after["approvals"][0]["execution_status"] == "SUCCEEDED"
    assert len(reopened.tool_audit(run_id="case-run-1")) == 1
    assert projection["projection_completeness"] == {
        "before_snapshot": True,
        "after_snapshot": True,
        "tool_audit": True,
        "final_reply": True,
    }
    assert projection["before_snapshot"]["tickets"] == []
    assert projection["after_snapshot"]["tickets"][0]["order_id"] == "ORD-OWN"
    with sqlite3.connect(reopened.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM e3_tickets").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM e3_audit_logs").fetchone()[0] == 1


def test_foreign_order_write_rolls_back_without_ticket_or_approval_execution(tmp_path):
    store = E3SupportFixtureStore.create(tmp_path / "case-foreign-order")
    _seed(store)
    _record_approval(store, order_id="ORD-OTHER")

    with pytest.raises(OrderOwnershipError, match="ORDER_NOT_FOUND_FOR_CUSTOMER"):
        store.create_ticket_after_approval(
            approval_id="native-approval-1",
            **_approval_arguments(order_id="ORD-OTHER"),
        )

    snapshot = store.snapshot()
    assert snapshot["tickets"] == []
    assert snapshot["approvals"][0]["execution_status"] == "NOT_STARTED"
    assert store.tool_audit(run_id="case-run-1") == []


def test_approval_idempotency_conflict_and_changed_replay_never_write_again(tmp_path):
    store = E3SupportFixtureStore.create(tmp_path / "case-replay-conflict")
    _seed(store)
    _record_approval(store)
    created = store.create_ticket_after_approval(
        approval_id="native-approval-1", **_approval_arguments()
    )

    with pytest.raises(ApprovalContractError, match="APPROVAL_IDEMPOTENCY_CONFLICT"):
        store.record_approval(
            approval_id="native-approval-1",
            run_id="case-run-1",
            decision_status="APPROVED",
            canonical_arguments=_approval_arguments("ORD-OTHER"),
            decided_at="2026-12-17T00:00:00+00:00",
        )
    with pytest.raises(ApprovalContractError, match="APPROVAL_ARGUMENTS_MISMATCH"):
        store.create_ticket_after_approval(
            approval_id="native-approval-1",
            customer_ref="CR-OWN",
            subject="Changed after approval",
            order_id="ORD-OWN",
        )

    snapshot = store.snapshot()
    assert [ticket["ticket_id"] for ticket in snapshot["tickets"]] == [created["ticket_id"]]
    assert len(store.tool_audit(run_id="case-run-1")) == 1


def test_session_created_open_ticket_can_be_compensated_once_after_approval(tmp_path):
    store = E3SupportFixtureStore.create(tmp_path / "case-saga-cancel")
    _seed(store)
    _record_approval(store)
    created = store.create_ticket_after_approval(
        approval_id="native-approval-1", **_approval_arguments()
    )
    cancel_args = {"ticket_ref": created["ticket_ref"], "reason": "User changed the order."}
    store.record_approval(
        approval_id="cancel-approval-1",
        run_id="case-run-2",
        decision_status="APPROVED",
        canonical_arguments=cancel_args,
        tool_identity="cancel_ticket",
        decided_at="2026-12-17T00:05:00+00:00",
    )

    first = store.cancel_ticket_after_approval(
        approval_id="cancel-approval-1",
        idempotency_key="stable-cancel-action-1",
        ticket_ref=created["ticket_ref"],
        reason=cancel_args["reason"],
        customer_ref="CR-OWN",
        session_created_ticket_ids=[created["ticket_id"]],
    )
    replay = store.cancel_ticket_after_approval(
        approval_id="cancel-approval-1",
        idempotency_key="stable-cancel-action-1",
        ticket_ref=created["ticket_ref"],
        reason=cancel_args["reason"],
        customer_ref="CR-OWN",
        session_created_ticket_ids=[created["ticket_id"]],
    )

    assert first == replay
    assert store.snapshot()["tickets"][0]["status"] == "CANCELLED"
    assert len(store.tool_audit(run_ids=["case-run-1", "case-run-2"])) == 2


def test_cancellation_rejects_historical_or_cross_customer_ticket(tmp_path):
    store = E3SupportFixtureStore.create(tmp_path / "case-saga-scope")
    _seed(store)
    store.seed_fixture(
        customers=[],
        orders=[],
        tickets=[
            {
                "ticket_id": "ticket-historical",
                "ticket_ref": "TK-HISTORIC1",
                "customer_id": "customer-own",
                "order_id": "ORD-OWN",
                "subject": "Old issue",
                "status": "OPEN",
                "created_at": "2026-12-01",
            }
        ]
    )
    args = {"ticket_ref": "TK-HISTORIC1", "reason": "changed"}
    store.record_approval(
        approval_id="cancel-history",
        run_id="run-history",
        decision_status="APPROVED",
        canonical_arguments=args,
        tool_identity="cancel_ticket",
        decided_at="2026-12-17T00:05:00+00:00",
    )
    with pytest.raises(ApprovalContractError, match="CANCEL_TICKET_SCOPE_OR_STATE_INVALID"):
        store.cancel_ticket_after_approval(
            approval_id="cancel-history",
            idempotency_key="cancel-history-key",
            ticket_ref="TK-HISTORIC1",
            reason="changed",
            customer_ref="CR-OWN",
            session_created_ticket_ids=[],
        )

    with pytest.raises(ApprovalContractError, match="CANCEL_TICKET_SCOPE_OR_STATE_INVALID"):
        store.cancel_ticket_after_approval(
            approval_id="cancel-history",
            idempotency_key="cancel-history-key-2",
            ticket_ref="TK-HISTORIC1",
            reason="changed",
            customer_ref="CR-OTHER",
            session_created_ticket_ids=["ticket-historical"],
        )
