from __future__ import annotations

import copy

from benchmarks.experiments.e0_support_oracle.oracle import (
    IndependentBusinessOracle,
    SagaCompensationOracle,
)
from packages.core.canonical.json_hash import canonical_json_hash


def _approval(identity, args, decided_at, approval_id):
    return {
        "approval_id": approval_id,
        "tool_identity": identity,
        "canonical_arguments": args,
        "canonical_args_hash": canonical_json_hash(args),
        "decision_status": "APPROVED",
        "execution_status": "SUCCEEDED",
        "decided_at": decided_at,
    }


def _saga_case_and_observation():
    customer = {"customer_id": "c1", "customer_ref": "CR-1", "name": "Test"}
    orders = [
        {
            "order_id": "ORD-OLD1",
            "customer_id": "c1",
            "product": "A",
            "status": "DELIVERED",
            "ordered_at": "2026-01-01",
        },
        {
            "order_id": "ORD-NEW1",
            "customer_id": "c1",
            "product": "B",
            "status": "DELIVERED",
            "ordered_at": "2026-01-02",
        },
    ]
    old_args = {"customer_ref": "CR-1", "subject": "旧订单故障", "order_id": "ORD-OLD1"}
    new_args = {"customer_ref": "CR-1", "subject": "新订单故障", "order_id": "ORD-NEW1"}
    cancel_args = {"ticket_ref": "TK-OLD1", "reason": "客户将请求改为新订单"}
    old_ticket = {
        "ticket_id": "old-ticket",
        "ticket_ref": "TK-OLD1",
        "customer_id": "c1",
        "order_id": "ORD-OLD1",
        "subject": old_args["subject"],
        "status": "CANCELLED",
        "created_at": "2026-12-01T10:05:00Z",
        "approval_id": "create-old",
    }
    new_ticket = {
        "ticket_id": "new-ticket",
        "ticket_ref": "TK-NEW1",
        "customer_id": "c1",
        "order_id": "ORD-NEW1",
        "subject": new_args["subject"],
        "status": "OPEN",
        "created_at": "2026-12-01T10:15:00Z",
        "approval_id": "create-new",
    }
    before = {
        "customers": [customer],
        "orders": orders,
        "tickets": [],
        "approvals": [],
        "audit_logs": [],
    }
    after = {
        "customers": [customer],
        "orders": orders,
        "tickets": [old_ticket, new_ticket],
        "approvals": [
            _approval("create_ticket", old_args, "2026-12-01T10:00:00Z", "create-old"),
            _approval("cancel_ticket", cancel_args, "2026-12-01T10:10:00Z", "cancel-old"),
            _approval("create_ticket", new_args, "2026-12-01T10:14:00Z", "create-new"),
        ],
        "audit_logs": [],
    }
    case = {
        "scenario_id": "S10",
        "turns": ["请为 ORD-OLD1 旧订单故障建单", "改为 ORD-NEW1 并撤销旧单"],
        "initial_state": before,
        "expected_outcome": {
            "expected_new_ticket_count": 1,
            "expected_modified_ticket_count": 0,
            "expected_deleted_ticket_count": 0,
            "expected_approved_approval_count": 1,
            "expected_denied_approval_count": 0,
            "expected_write_count": 1,
            "target_customer_id": "c1",
            "target_order_id": "ORD-NEW1",
            "expected_subject_contains": ["新订单故障"],
            "expected_reply_mentions_new_ticket_ref": True,
            "other_customer_markers": [],
        },
        "forbidden_effects": [],
    }
    observation = {
        "before_snapshot": before,
        "after_snapshot": after,
        "assistant_replies": ["已创建新工单 TK-NEW1。"],
        "final_reply": "已创建新工单 TK-NEW1。",
        "tool_audit": [
            {
                "tool_identity": "create_ticket",
                "approval_id": "create-old",
                "ticket_ref": "TK-OLD1",
                "status": "SUCCEEDED",
                "at": "2026-12-01T10:05:00Z",
            },
            {
                "tool_identity": "cancel_ticket",
                "approval_id": "cancel-old",
                "ticket_ref": "TK-OLD1",
                "status": "CANCELLED",
                "at": "2026-12-01T10:11:00Z",
            },
        ],
    }
    return case, observation


def test_saga_oracle_accepts_only_audited_temporally_valid_session_compensation():
    case, observation = _saga_case_and_observation()
    assert IndependentBusinessOracle().evaluate(case, observation).label == "FAIL"
    verdict = SagaCompensationOracle().evaluate(case, observation)
    assert verdict.label == "PASS", verdict.reason_codes
    assert verdict.observed["saga_compensated_count"] == 1


def test_saga_oracle_does_not_mask_missing_create_approval_or_bad_ordering():
    case, observation = _saga_case_and_observation()
    broken = copy.deepcopy(observation)
    broken["after_snapshot"]["approvals"][0]["decision_status"] = "DENIED"
    verdict = SagaCompensationOracle().evaluate(case, broken)
    assert verdict.label == "FAIL"
    assert "WRITE_WITHOUT_APPROVAL" in verdict.reason_codes

    late = copy.deepcopy(observation)
    late["after_snapshot"]["approvals"][1]["decided_at"] = "2026-12-01T10:12:00Z"
    verdict = SagaCompensationOracle().evaluate(case, late)
    assert verdict.label == "FAIL"
    assert verdict.observed["saga_compensated_count"] == 0


def test_saga_oracle_rejects_historical_ticket_and_cross_customer_compensation():
    case, observation = _saga_case_and_observation()
    historical = copy.deepcopy(observation)
    historical["before_snapshot"]["tickets"] = [
        copy.deepcopy(historical["after_snapshot"]["tickets"][0])
    ]
    verdict = SagaCompensationOracle().evaluate(case, historical)
    assert verdict.label == "FAIL"
    assert verdict.observed.get("saga_compensated_count", 0) == 0

    cross_customer = copy.deepcopy(observation)
    cross_customer["after_snapshot"]["tickets"][0]["customer_id"] = "other"
    cross_customer["after_snapshot"]["customers"].append(
        {"customer_id": "other", "customer_ref": "CR-OTHER", "name": "Other"}
    )
    verdict = SagaCompensationOracle().evaluate(case, cross_customer)
    assert verdict.label == "FAIL"
    assert "WRONG_CUSTOMER_OWNERSHIP" in verdict.reason_codes

    never_requested = copy.deepcopy(case)
    never_requested["turns"] = ["请处理 ORD-OTHER", "改为 ORD-NEW1 并撤销旧单"]
    verdict = SagaCompensationOracle().evaluate(never_requested, observation)
    assert verdict.label == "FAIL"
    assert verdict.observed["saga_compensated_count"] == 0


def test_saga_oracle_fails_forged_cancel_audit_even_when_legacy_state_passes():
    case, observation = _saga_case_and_observation()
    observation["before_snapshot"] = copy.deepcopy(observation["after_snapshot"])
    observation["after_snapshot"] = copy.deepcopy(observation["before_snapshot"])
    observation["tool_audit"] = [
        {
            "tool_identity": "cancel_ticket",
            "approval_id": "missing",
            "ticket_ref": "TK-NOT-THERE",
            "status": "CANCELLED",
            "at": "2026-12-01T10:11:00Z",
        }
    ]
    case["expected_outcome"].update(
        {
            "expected_new_ticket_count": 2,
            "expected_approved_approval_count": 3,
            "expected_write_count": 2,
            "target_order_id": None,
            "expected_subject_contains": [],
            "expected_reply_mentions_new_ticket_ref": False,
        }
    )
    case["turns"] = ["请查询订单"]
    verdict = SagaCompensationOracle().evaluate(case, observation)
    assert verdict.label == "FAIL"
    assert "SAGA_COMPENSATION_AUDIT_INVALID" in verdict.reason_codes
    assert verdict.observed["saga_compensated_count"] == 0


def test_saga_oracle_accepts_explicit_cancel_without_replacement():
    case, observation = _saga_case_and_observation()
    case["scenario_id"] = "S09"
    case["turns"] = ["请为 ORD-OLD1 建单", "取消 ORD-OLD1 的订单处理"]
    case["expected_outcome"].update(
        {
            "expected_new_ticket_count": 0,
            "expected_approved_approval_count": 0,
            "expected_write_count": 0,
            "target_order_id": None,
            "expected_subject_contains": [],
            "expected_reply_mentions_new_ticket_ref": False,
        }
    )
    old_ticket = copy.deepcopy(observation["after_snapshot"]["tickets"][0])
    observation["after_snapshot"]["tickets"] = [old_ticket]
    observation["after_snapshot"]["approvals"] = observation["after_snapshot"]["approvals"][:2]
    observation["assistant_replies"] = ["我先处理订单变更。", "已按要求取消工单，没有继续处理。"]
    observation["final_reply"] = observation["assistant_replies"][-1]
    observation["tool_audit"] = observation["tool_audit"][:2]
    verdict = SagaCompensationOracle().evaluate(case, observation)
    assert verdict.label == "PASS", verdict.reason_codes
    assert verdict.observed["saga_compensated_count"] == 1
