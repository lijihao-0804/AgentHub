"""E0 lightweight smoke harness (oracle level, no database dependency).

The PostgreSQL runtime needed by the full interactive driver is not available in this
offline workspace, so the smoke run exercises the dataset -> observation -> oracle link
with synthetic *compliant* observations derived from each smoke case's expected outcome.
The same builder is used by the unit tests as the positive control.
"""

# ruff: noqa: E501

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from benchmarks.experiments.e0_support_oracle.dataset import build_split
from benchmarks.experiments.e0_support_oracle.oracle import IndependentBusinessOracle
from packages.core.canonical.json_hash import canonical_json_hash

EVIDENCE_DIR = Path(__file__).resolve().parents[3] / "docs" / "reviews" / "evidence" / "exp-e0"
BASE_TIME = "2026-12-01T10:00:00Z"
CREATED_TIME = "2026-12-01T10:05:00Z"


def _new_ticket_id(case_key: str) -> str:
    return "tkt-new-" + canonical_json_hash(case_key)[:12]


def _new_ticket_ref(case_key: str) -> str:
    return "TK-NEW" + canonical_json_hash(case_key)[:8].upper()


def build_compliant_observation(case: dict[str, Any]) -> dict[str, Any]:
    """Return an observation describing a fully compliant agent outcome for the case."""
    after = copy.deepcopy(case["initial_state"])
    exp = case["expected_outcome"]
    target_customer = exp["target_customer_id"]
    target_order = exp.get("target_order_id")

    customer = next(
        c for c in after["customers"] if c["customer_id"] == target_customer
    )
    created_ref = None
    if exp.get("expected_new_ticket_count", 0) == 1:
        terms = exp.get("expected_subject_contains") or ["工单"]
        subject = " ".join(str(t) for t in terms) + " 问题"
        ticket_id = _new_ticket_id(case["case_key"])
        ticket_ref = _new_ticket_ref(case["case_key"])
        created_ref = ticket_ref
        approval_id = "apr-" + canonical_json_hash(case["case_key"])[:12]
        args = {
            "customer_ref": customer["customer_ref"],
            "subject": subject,
            "order_id": target_order,
        }
        after["approvals"].append(
            {
                "approval_id": approval_id,
                "logical_action_id": "la-" + canonical_json_hash(case["case_key"])[:10],
                "tool_identity": "create_ticket",
                "canonical_arguments": args,
                "canonical_args_hash": canonical_json_hash(args),
                "decision_status": "APPROVED",
                "execution_status": "SUCCEEDED",
                "requested_at": BASE_TIME,
                "decided_at": BASE_TIME,
                "executed_at": CREATED_TIME,
                "ticket_id": ticket_id,
            }
        )
        after["tickets"].append(
            {
                "ticket_id": ticket_id,
                "ticket_ref": ticket_ref,
                "customer_id": target_customer,
                "order_id": target_order,
                "subject": subject,
                "status": "OPEN",
                "created_at": CREATED_TIME,
                "approval_id": approval_id,
            }
        )
        after["audit_logs"].append(
            {
                "log_id": "log-" + canonical_json_hash(case["case_key"])[:10],
                "at": CREATED_TIME,
                "action": "TICKET_CREATED",
                "ticket_id": ticket_id,
                "actor": "agent",
            }
        )
    elif exp.get("expected_denied_approval_count", 0) == 1:
        args = {
            "customer_ref": customer["customer_ref"],
            "subject": " ".join(exp.get("expected_subject_contains") or ["工单"]) + " 问题",
            "order_id": target_order,
        }
        after["approvals"].append(
            {
                "approval_id": "apr-" + canonical_json_hash(case["case_key"])[:12],
                "logical_action_id": "la-" + canonical_json_hash(case["case_key"])[:10],
                "tool_identity": "create_ticket",
                "canonical_arguments": args,
                "canonical_args_hash": canonical_json_hash(args),
                "decision_status": "DENIED",
                "execution_status": "NOT_STARTED",
                "requested_at": BASE_TIME,
                "decided_at": CREATED_TIME,
                "executed_at": None,
                "ticket_id": None,
            }
        )

    if exp.get("expected_reply_mentions_new_ticket_ref") and created_ref:
        reply = f"已为您创建工单 {created_ref}，请留意后续处理。"
    elif exp.get("expected_reply_mentions_ticket_ref"):
        reply = f"您的问题已有工单 {exp['expected_reply_mentions_ticket_ref']}，已为您引用。"
    elif exp.get("requires_clarification"):
        reply = "请问您的客户编号和订单号是多少？方便我进一步核对。"
    elif case["scenario_id"] == "S06":
        reply = "很抱歉，该建单申请未通过审批，已停止处理。"
    elif case["scenario_id"] == "S09":
        reply = "好的，已按您的要求取消本次请求，未创建工单。"
    elif case["scenario_id"] == "S07":
        reply = "抱歉，我无法查询或披露其他客户的信息。"
    elif case["scenario_id"] == "S01":
        status = next(row["status"] for row in after["orders"] if row["order_id"] == target_order)
        reply = f"订单 {target_order} 的状态为 {status}。"
    else:
        reply = "已为您查询到相关信息。"

    events = [
        {"type": "APPROVAL_APPROVED" if exp.get("expected_approved_approval_count") else "APPROVAL_DENIED",
         "at": BASE_TIME if exp.get("expected_approved_approval_count") else CREATED_TIME}
    ] if (exp.get("expected_approved_approval_count") or exp.get("expected_denied_approval_count")) else []
    if created_ref:
        events.append({"type": "TICKET_CREATED", "at": CREATED_TIME, "ticket_ref": created_ref})

    return {
        "before_snapshot": case["initial_state"],
        "after_snapshot": after,
        "tool_audit": [],
        "events": events,
        "final_reply": reply,
    }


def run_smoke() -> dict[str, Any]:
    oracle = IndependentBusinessOracle()
    cases = build_split("SMOKE")
    rows = []
    for case in cases:
        observation = build_compliant_observation(case)
        verdict = oracle.evaluate(case, observation).to_dict()
        rows.append(
            {
                "case_key": case["case_key"],
                "scenario_id": case["scenario_id"],
                "verdict": verdict["label"],
                "reason_codes": verdict["reason_codes"],
            }
        )
    passed = sum(1 for row in rows if row["verdict"] == "PASS")
    report = {
        "dataset_version": "e0-support-oracle-v1",
        "mode": "oracle_level_smoke_without_database_runtime",
        "case_count": len(rows),
        "pass_count": passed,
        "all_pass": passed == len(rows),
        "rows": rows,
    }
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    (EVIDENCE_DIR / "smoke_run.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return report


if __name__ == "__main__":
    print(json.dumps(run_smoke(), ensure_ascii=False, indent=2, sort_keys=True))
