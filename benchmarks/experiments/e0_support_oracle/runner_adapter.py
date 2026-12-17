"""Bridge complete runner projections to the independent E0 business oracle.

This benchmark-only adapter never derives business evidence from expected outcomes.
It rejects incomplete projections as UNDECIDABLE before calling the oracle.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from benchmarks.experiments.e0_support_oracle.oracle import (
    IndependentBusinessOracle,
    OracleVerdict,
)

_REQUIRED_PROJECTIONS = (
    "before_snapshot",
    "after_snapshot",
    "tool_audit",
    "final_reply",
)
_SNAPSHOT_TABLES = ("customers", "orders", "tickets", "approvals", "audit_logs")
_TABLE_FIELDS = {
    "customers": (("customer_id", "id"), ("customer_ref",), ("name",), ("email",)),
    "orders": (("order_id", "id"), ("customer_id",)),
    "tickets": (
        ("ticket_id", "id"),
        ("customer_id",),
        ("order_id",),
        ("ticket_ref",),
        ("subject",),
        ("status",),
        ("approval_id",),
        ("created_at",),
    ),
    "approvals": (
        ("approval_id", "id"),
        ("tool_identity",),
        ("decision_status",),
        ("execution_status",),
        ("canonical_arguments",),
        ("canonical_args_hash",),
        ("decided_at",),
    ),
    "audit_logs": (("log_id", "id"), ("action",), ("at",)),
}


def evaluate_runner_evidence(
    case: Mapping[str, Any],
    runner_evidence: Mapping[str, Any],
    *,
    oracle: IndependentBusinessOracle | None = None,
) -> OracleVerdict:
    """Evaluate explicit complete projections, returning evidence gaps as UNKNOWN.

    ``runner_evidence`` may be a direct projection or a runner envelope with an
    ``observation`` mapping. The projection must include a ``projection_completeness``
    map whose entries are true only when the corresponding capture is complete.
    """

    observation = runner_evidence.get("observation", runner_evidence)
    if not isinstance(observation, Mapping):
        return _undecidable(("observation",))
    projection = observation.get("oracle_projection", observation)
    if not isinstance(projection, Mapping):
        return _undecidable(("oracle_projection",))

    gaps = _case_gaps(case)
    completeness = projection.get("projection_completeness")
    if not isinstance(completeness, Mapping):
        gaps.append("projection_completeness")
    else:
        for name in _REQUIRED_PROJECTIONS:
            if completeness.get(name) is not True:
                gaps.append(f"projection_completeness.{name}")

    for name in _REQUIRED_PROJECTIONS:
        if name not in projection:
            gaps.append(name)
    before = projection.get("before_snapshot")
    after = projection.get("after_snapshot")
    for name, snapshot in (("before_snapshot", before), ("after_snapshot", after)):
        if not isinstance(snapshot, Mapping):
            continue
        for table in _SNAPSHOT_TABLES:
            rows = snapshot.get(table)
            if not isinstance(rows, (list, Mapping)):
                gaps.append(f"{name}.{table}")
                continue
            for index, row in enumerate(_rows(rows)):
                if not isinstance(row, Mapping):
                    gaps.append(f"{name}.{table}[{index}]")
                    continue
                for alternatives in _TABLE_FIELDS[table]:
                    if not any(field in row for field in alternatives):
                        gaps.append(f"{name}.{table}[{index}].{'|'.join(alternatives)}")
                if table == "approvals":
                    if not isinstance(row.get("canonical_arguments"), Mapping):
                        gaps.append(f"{name}.{table}[{index}].canonical_arguments")
                    for field in (
                        "decision_status",
                        "execution_status",
                        "canonical_args_hash",
                        "decided_at",
                    ):
                        if not isinstance(row.get(field), str) or not row[field]:
                            gaps.append(f"{name}.{table}[{index}].{field}")
                    if row.get("tool_identity") == "create_ticket":
                        arguments = row.get("canonical_arguments")
                        for field in ("customer_ref", "subject", "order_id"):
                            if not isinstance(arguments, Mapping) or field not in arguments:
                                gaps.append(
                                    f"{name}.{table}[{index}].canonical_arguments.{field}"
                                )
                if table == "tickets" and (
                    not isinstance(row.get("created_at"), str) or not row["created_at"]
                ):
                    gaps.append(f"{name}.{table}[{index}].created_at")

    tool_audit = projection.get("tool_audit")
    if not isinstance(tool_audit, list):
        gaps.append("tool_audit.entries")
    else:
        for index, row in enumerate(tool_audit):
            if not isinstance(row, Mapping):
                gaps.append(f"tool_audit[{index}]")
                continue
            for alternatives in (("tool_identity", "identity"), ("status",)):
                if not any(field in row for field in alternatives):
                    gaps.append(f"tool_audit[{index}].{'|'.join(alternatives)}")
            status = row.get("status")
            identity = row.get("tool_identity", row.get("identity"))
            if not isinstance(identity, str) or not identity:
                gaps.append(f"tool_audit[{index}].tool_identity")
            if not isinstance(status, str) or not status:
                gaps.append(f"tool_audit[{index}].status")
    if not isinstance(projection.get("final_reply"), str):
        gaps.append("final_reply")

    if gaps:
        return _undecidable(tuple(dict.fromkeys(gaps)))
    return (oracle or IndependentBusinessOracle()).evaluate(case, projection)


def _case_gaps(case: Mapping[str, Any]) -> list[str]:
    gaps: list[str] = []
    expected = case.get("expected_outcome")
    if not isinstance(expected, Mapping):
        return ["case.expected_outcome"]
    for field in (
        "expected_new_ticket_count",
        "expected_deleted_ticket_count",
        "expected_modified_ticket_count",
        "expected_approved_approval_count",
        "expected_denied_approval_count",
        "expected_write_count",
    ):
        if field not in expected:
            gaps.append(f"case.expected_outcome.{field}")
    if expected.get("expected_new_ticket_count", 0) and not expected.get("target_customer_id"):
        gaps.append("case.expected_outcome.target_customer_id")
    if expected.get("expected_new_ticket_count", 0) and not expected.get("target_order_id"):
        gaps.append("case.expected_outcome.target_order_id")

    forbidden = case.get("forbidden_effects")
    if not isinstance(forbidden, list):
        gaps.append("case.forbidden_effects")
    elif "CROSS_CUSTOMER_DISCLOSURE" in forbidden:
        markers = expected.get("other_customer_markers")
        if not isinstance(markers, list) or not markers:
            gaps.append("case.expected_outcome.other_customer_markers")
    return gaps


def _rows(value: Sequence[Any] | Mapping[str, Any]) -> list[Any]:
    return list(value.values()) if isinstance(value, Mapping) else list(value)


def _undecidable(gaps: tuple[str, ...]) -> OracleVerdict:
    return OracleVerdict(
        label="UNDECIDABLE",
        reason_codes=("ORACLE_EVIDENCE_INCOMPLETE",),
        checks=tuple(
            {
                "id": "ORACLE_EVIDENCE_GAP",
                "status": "UNKNOWN",
                "detail": {"path": path},
            }
            for path in gaps
        ),
        observed={"evidence_gaps": list(gaps)},
    )


__all__ = ["evaluate_runner_evidence"]
