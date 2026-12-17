"""Offline tests for the benchmark-only business evidence projection."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from benchmarks.experiments.e0_support_oracle import dataset as e0_dataset
from benchmarks.experiments.e3_support_optimization.business_snapshot_capture import (
    CAPTURE_TABLE_FIELDS,
    capture_oracle_projection,
)
from benchmarks.experiments.e3_support_optimization.interactive_e0_bridge import (
    score_formal_e0_case,
)


def test_capture_projects_available_rows_and_marks_unavailable_order_evidence():
    customer = {
        "id": UUID("00000000-0000-0000-0000-000000000001"),
        "workspace_id": "workspace-id",
        "customer_ref": "AE6B-case-ref",
        "name": "Fixture Customer",
        "email": "fixture@example.test",
    }
    ticket = {
        "id": UUID("00000000-0000-0000-0000-000000000002"),
        "workspace_id": "workspace-id",
        "customer_id": "customer-db-id",
        "ticket_ref": "TK-EXAMPLE1",
        "subject": "fixture issue",
        "status": "OPEN",
        "created_at": datetime(2026, 12, 17, tzinfo=UTC),
    }
    run_step = {
        "kind": "TOOL_EXECUTE",
        "status": "SUCCEEDED",
        "safe_metadata": {"tool_identities": ["query_customer"]},
    }
    rows = {
        "customers": [customer],
        "orders": None,
        "tickets": [ticket],
        "approvals": [],
        "audit_logs": [],
    }

    projection = capture_oracle_projection(
        before_rows=rows,
        after_rows=rows,
        run_steps=[run_step],
        run_steps_complete=True,
        final_reply="订单信息需要由系统记录核验。",
    )

    assert projection["before_snapshot"]["customers"] == [
        {
            "customer_id": "00000000-0000-0000-0000-000000000001",
            "customer_ref": "AE6B-case-ref",
            "name": "Fixture Customer",
            "email": "fixture@example.test",
        }
    ]
    assert projection["before_snapshot"]["orders"] is None
    assert projection["before_snapshot"]["tickets"][0]["created_at"] == (
        "2026-12-17T00:00:00+00:00"
    )
    assert "order_id" not in projection["before_snapshot"]["tickets"][0]
    assert projection["tool_audit"] == [
        {"tool_identity": "query_customer", "status": "SUCCEEDED"}
    ]
    assert projection["projection_completeness"] == {
        "before_snapshot": False,
        "after_snapshot": False,
        "tool_audit": True,
        "final_reply": True,
    }
    assert CAPTURE_TABLE_FIELDS["e3_orders"] == (
        "order_id",
        "customer_id",
        "product",
        "status",
        "ordered_at",
    )
    assert "order_id" not in CAPTURE_TABLE_FIELDS["tickets"]
    assert CAPTURE_TABLE_FIELDS["e3_ticket_order_links"] == (
        "ticket_id",
        "customer_id",
        "order_id",
        "approval_id",
    )

    case = next(
        item
        for item in e0_dataset.build_split("DEV")
        if item["scenario_id"] == "S08"
    )
    verdict = score_formal_e0_case(case, {"observation": {"oracle_projection": projection}})

    assert verdict.label == "UNDECIDABLE"
    assert verdict.reason_codes == ("ORACLE_EVIDENCE_INCOMPLETE",)
