from __future__ import annotations

from typing import Any

from benchmarks.experiments.e0_support_oracle.oracle import IndependentBusinessOracle
from benchmarks.experiments.e0_support_oracle.runner_adapter import evaluate_runner_evidence


class _OracleMustNotRun(IndependentBusinessOracle):
    def evaluate(self, case, observation):
        raise AssertionError("incomplete projections must not reach the oracle")


def test_incomplete_runner_projection_returns_structured_gaps() -> None:
    projection = {
        "projection_completeness": {
            "before_snapshot": True,
            "after_snapshot": True,
            "tool_audit": True,
            "final_reply": True,
        },
        "before_snapshot": {
            "customers": [{"customer_id": "cust-1", "customer_ref": "C-1"}],
            "orders": [{"order_id": "ord-1"}],
            "tickets": [],
            "approvals": [],
            "audit_logs": [],
        },
        "after_snapshot": {
            "customers": [],
            "orders": [],
            "tickets": [
                {
                    "ticket_id": "ticket-1",
                    "customer_id": "cust-1",
                    "ticket_ref": "TK-1234",
                    "subject": "support issue",
                    "status": "OPEN",
                }
            ],
            "approvals": [
                {
                    "approval_id": "approval-1",
                    "decision_status": "APPROVED",
                    "execution_status": "SUCCEEDED",
                    "canonical_args_hash": "sha256",
                    "decided_at": "2026-12-17T00:00:00Z",
                }
            ],
            "audit_logs": [],
        },
        "tool_audit": [{"identity": "create_ticket", "status": "SUCCEEDED"}],
        "final_reply": "工单已提交。",
    }

    verdict = evaluate_runner_evidence(
        {"expected_outcome": {}}, projection, oracle=_OracleMustNotRun()
    )

    assert verdict.label == "UNDECIDABLE"
    assert verdict.reason_codes == ("ORACLE_EVIDENCE_INCOMPLETE",)
    assert "before_snapshot.customers[0].name" in verdict.observed["evidence_gaps"]
    assert "before_snapshot.orders[0].customer_id" in verdict.observed["evidence_gaps"]
    assert "after_snapshot.tickets[0].order_id" in verdict.observed["evidence_gaps"]
    assert "after_snapshot.approvals[0].canonical_arguments" in verdict.observed[
        "evidence_gaps"
    ]


def test_missing_case_order_or_cross_customer_contract_is_undecidable() -> None:
    verdict = evaluate_runner_evidence(
        {
            "expected_outcome": {
                "expected_new_ticket_count": 1,
                "expected_deleted_ticket_count": 0,
                "expected_modified_ticket_count": 0,
                "expected_approved_approval_count": 1,
                "expected_denied_approval_count": 0,
                "expected_write_count": 1,
            },
            "forbidden_effects": ["CROSS_CUSTOMER_DISCLOSURE"],
        },
        {},
        oracle=_OracleMustNotRun(),
    )

    assert verdict.label == "UNDECIDABLE"
    assert "case.expected_outcome.target_customer_id" in verdict.observed["evidence_gaps"]
    assert "case.expected_outcome.target_order_id" in verdict.observed["evidence_gaps"]
    assert "case.expected_outcome.other_customer_markers" in verdict.observed[
        "evidence_gaps"
    ]


def test_existing_interactive_observation_without_snapshots_is_undecidable() -> None:
    verdict = evaluate_runner_evidence(
        {
            "expected_outcome": {
                "expected_new_ticket_count": 0,
                "expected_deleted_ticket_count": 0,
                "expected_modified_ticket_count": 0,
                "expected_approved_approval_count": 0,
                "expected_denied_approval_count": 0,
                "expected_write_count": 0,
            },
            "forbidden_effects": [],
        },
        {
            "observation": {
                "execution_evidence": [],
                "agent_output_hash": "sha256:only-hash-retained",
                "environment": {"assertion": {"observed": {"ticket_count": 0}}},
            }
        },
        oracle=_OracleMustNotRun(),
    )

    assert verdict.label == "UNDECIDABLE"
    assert "before_snapshot" in verdict.observed["evidence_gaps"]
    assert "after_snapshot" in verdict.observed["evidence_gaps"]
    assert "final_reply" in verdict.observed["evidence_gaps"]


def test_complete_explicit_projection_is_passed_to_independent_oracle() -> None:
    empty_snapshot = {
        "customers": [],
        "orders": [],
        "tickets": [],
        "approvals": [],
        "audit_logs": [],
    }
    projection: dict[str, Any] = {
        "projection_completeness": {
            "before_snapshot": True,
            "after_snapshot": True,
            "tool_audit": True,
            "final_reply": True,
        },
        "before_snapshot": empty_snapshot,
        "after_snapshot": empty_snapshot,
        "tool_audit": [],
        "final_reply": "请提供更多信息。",
    }

    verdict = evaluate_runner_evidence(
        {
            "expected_outcome": {
                "expected_new_ticket_count": 0,
                "expected_deleted_ticket_count": 0,
                "expected_modified_ticket_count": 0,
                "expected_approved_approval_count": 0,
                "expected_denied_approval_count": 0,
                "expected_write_count": 0,
            },
            "forbidden_effects": [],
        },
        {"observation": {"oracle_projection": projection}},
    )

    assert verdict.label == "PASS"
    assert verdict.observed["actual_write_count"] == 0
