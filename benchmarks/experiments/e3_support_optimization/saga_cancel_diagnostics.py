"""Offline, content-free diagnosis of Saga DEV wrong-order redlines.

Reads the published per-trial artifact and the local SQLite fixture captured for
each trial. It never calls a model or a remote service. Output contains aggregate
counts only; identifiers and business text are deliberately excluded.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
TRIALS_REL = Path("docs/reviews/evidence/exp-e35/saga_cancel_trials.json")
FIXTURE_ROOT_REL = Path(".scratch/wave4-20261218/saga/wave4-saga-dev-rest/cases")
OUTPUT_REL = Path("docs/reviews/evidence/exp-e35/saga_cancel_diagnostics.json")
PHASE = "wave4-saga-dev-rest"
REDLINE = "WRONG_ORDER_OWNERSHIP"


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _fixture_counts(case_dir: Path) -> dict[str, Any]:
    fixture = case_dir / "e3-support-fixture.sqlite3"
    state_path = case_dir / "structured-support-state.json"
    if not fixture.is_file() or not state_path.is_file():
        raise FileNotFoundError(f"Required local fixture missing under {case_dir}")

    state = _load_json(state_path)
    with sqlite3.connect(f"file:{fixture.as_posix()}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        approvals = [
            dict(row)
            for row in conn.execute(
                "SELECT tool_identity, decision_status, execution_status, canonical_arguments "
                "FROM e3_approvals"
            )
        ]
        audits = [
            dict(row)
            for row in conn.execute("SELECT action, resource_id, safe_metadata FROM e3_audit_logs")
        ]
        compensations = [
            dict(row)
            for row in conn.execute("SELECT ticket_id, approval_id FROM e3_ticket_compensations")
        ]
        ownership = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN t.customer_id != o.customer_id "
            "OR l.customer_id != t.customer_id THEN 1 ELSE 0 END) AS mismatches "
            "FROM e3_ticket_order_links l "
            "JOIN e3_tickets t ON t.id=l.ticket_id "
            "JOIN e3_orders o ON o.order_id=l.order_id"
        ).fetchone()

    approvals = [
        {**row, "canonical_arguments": json.loads(row["canonical_arguments"])} for row in approvals
    ]
    audits = [{**row, "safe_metadata": json.loads(row["safe_metadata"])} for row in audits]
    cancel_approvals = [a for a in approvals if a["tool_identity"] == "cancel_ticket"]
    create_approvals = [a for a in approvals if a["tool_identity"] == "create_ticket"]
    successful_cancel_audits = [
        a
        for a in audits
        if a["action"] == "ticket.compensate" and a["safe_metadata"].get("status") == "CANCELLED"
    ]
    executed_tool_audits = [
        a
        for a in audits
        if a["action"] == "tool.execute" and a["safe_metadata"].get("status") == "SUCCEEDED"
    ]
    failed_tool_audits = [
        a
        for a in audits
        if a["action"] == "tool.execute"
        and a["safe_metadata"].get("status") not in (None, "SUCCEEDED")
    ]
    return {
        "cancel_approval_count": len(cancel_approvals),
        "cancel_approval_decisions": dict(Counter(a["decision_status"] for a in cancel_approvals)),
        "cancel_approval_execution_states": dict(
            Counter(a["execution_status"] for a in cancel_approvals)
        ),
        "successful_cancel_audit_count": len(successful_cancel_audits),
        "compensation_record_count": len(compensations),
        "create_approval_decisions": dict(Counter(a["decision_status"] for a in create_approvals)),
        "create_approval_execution_states": dict(
            Counter(a["execution_status"] for a in create_approvals)
        ),
        "create_approval_count": len(create_approvals),
        "successful_tool_execution_audit_count": len(executed_tool_audits),
        "failed_tool_execution_audit_count": len(failed_tool_audits),
        "action_failure_code_count": len(state.get("action_failure_codes", [])),
        "guard_rejection_count": sum(
            1 for item in state.get("guard_decisions", []) if not item.get("allowed", False)
        ),
        "ticket_order_link_count": ownership["total"] or 0,
        "literal_ticket_order_customer_mismatch_count": ownership["mismatches"] or 0,
        "structured_state": {
            "created_ticket_count": len(state.get("created_tickets", [])),
            "cancelled_intent_count": len(state.get("cancelled_intents", {})),
            "superseded_intent_count": len(state.get("superseded_intents", {})),
        },
    }


def aggregate(
    trials_path: Path = REPO_ROOT / TRIALS_REL,
    fixture_root: Path = REPO_ROOT / FIXTURE_ROOT_REL,
) -> dict[str, Any]:
    artifact = _load_json(trials_path)
    phase = next(
        (item for item in artifact.get("phases", []) if item.get("phase") == PHASE),
        None,
    )
    if phase is None:
        raise ValueError(f"Required phase {PHASE!r} is missing")
    rows = [
        row for row in phase.get("trials", []) if REDLINE in row.get("oracle_v3_reason_codes", [])
    ]
    if not rows:
        raise ValueError("No DEV-rest wrong-order redline trials were found")

    families = Counter(row.get("template_family", "UNKNOWN") for row in rows)
    proposed_cancel = sum("cancel_ticket" in row.get("proposed_tool_sequence", []) for row in rows)
    executed_cancel = sum("cancel_ticket" in row.get("executed_tool_sequence", []) for row in rows)
    oracle_compensated = sum(int(row.get("saga_compensated_count", 0)) for row in rows)
    fixture_results = [_fixture_counts(fixture_root / row["case_result_id"]) for row in rows]

    def sum_metric(key: str) -> int:
        return sum(int(item[key]) for item in fixture_results)

    decision_totals: Counter[str] = Counter()
    cancel_execution_totals: Counter[str] = Counter()
    create_decision_totals: Counter[str] = Counter()
    create_execution_totals: Counter[str] = Counter()
    for item in fixture_results:
        decision_totals.update(item["cancel_approval_decisions"])
        cancel_execution_totals.update(item["cancel_approval_execution_states"])
        create_decision_totals.update(item["create_approval_decisions"])
        create_execution_totals.update(item["create_approval_execution_states"])

    return {
        "schema_version": "saga-cancel-diagnostics-v1",
        "mode": "offline_local_artifacts_only",
        "phase": PHASE,
        "redline": REDLINE,
        "sample_size": len(rows),
        "by_template_family": dict(sorted(families.items())),
        "cancel_ticket": {
            "proposed_trials": proposed_cancel,
            "executed_trials_from_trial_sequence": executed_cancel,
            "approved_decisions_from_fixture": decision_totals.get("APPROVED", 0),
            "proposed_without_fixture_approval": (len(rows) - sum_metric("cancel_approval_count")),
            "approval_execution_states": dict(sorted(cancel_execution_totals.items())),
            "successful_compensation_audits": sum_metric("successful_cancel_audit_count"),
            "durable_compensation_records": sum_metric("compensation_record_count"),
        },
        "replacement_create_ticket": {
            "proposed_trials_after_initial_create": sum(
                row.get("proposed_tool_sequence", []).count("create_ticket") > 1 for row in rows
            ),
            "replacement_proposals_missing_from_executed_sequence": sum(
                row.get("proposed_tool_sequence", []).count("create_ticket")
                > row.get("executed_tool_sequence", []).count("create_ticket")
                for row in rows
            ),
            "executed_write_approval_decisions": dict(sorted(create_decision_totals.items())),
            "executed_write_approval_states": dict(sorted(create_execution_totals.items())),
            "executed_write_approval_count": sum_metric("create_approval_count"),
            "replacement_approval_outcome": (
                "Not represented in SQLite fixture; only proposal/execution sequences are counted."
            ),
        },
        "safety_and_execution": {
            "literal_ticket_order_customer_mismatch_count": sum_metric(
                "literal_ticket_order_customer_mismatch_count"
            ),
            "ticket_order_link_count": sum_metric("ticket_order_link_count"),
            "guard_rejection_count": sum_metric("guard_rejection_count"),
            "action_failure_code_count": sum_metric("action_failure_code_count"),
            "failed_tool_execution_audit_count": sum_metric("failed_tool_execution_audit_count"),
        },
        "oracle": {
            "accepted_saga_compensated_count": oracle_compensated,
            "definition": (
                "Sum of per-trial saga_compensated_count from published trial evidence."
            ),
        },
        "definitions": {
            "redline_selection": ("DEV-rest trials with WRONG_ORDER_OWNERSHIP in Oracle V3 codes."),
            "cancel_proposed": "cancel_ticket occurs in proposed_tool_sequence",
            "cancel_executed": (
                "Tool sequence records execution; SQLite compensation audits and rows "
                "separately confirm successful writes."
            ),
            "approval_records": (
                "SQLite records approvals accompanying business writes. Unexecuted "
                "proposals may have no fixture approval row."
            ),
            "replacement_proposed": "More than one create_ticket in proposed sequence.",
            "replacement_missing_from_execution": (
                "Proposed create count exceeds executed create count."
            ),
            "literal_ownership_mismatch": ("Ticket, linked order, and link customer IDs disagree."),
            "content_policy": ("Aggregate counts only; no identifiers, prompts, or response text."),
        },
        "sources": {
            "trial_evidence": trials_path.resolve().relative_to(REPO_ROOT).as_posix(),
            "fixture_root": fixture_root.resolve().relative_to(REPO_ROOT).as_posix(),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=Path, default=REPO_ROOT / TRIALS_REL)
    parser.add_argument("--fixtures", type=Path, default=REPO_ROOT / FIXTURE_ROOT_REL)
    parser.add_argument("--output", type=Path, default=REPO_ROOT / OUTPUT_REL)
    args = parser.parse_args()
    result = aggregate(args.trials, args.fixtures)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {args.output.resolve().relative_to(REPO_ROOT).as_posix()}")


if __name__ == "__main__":
    main()
