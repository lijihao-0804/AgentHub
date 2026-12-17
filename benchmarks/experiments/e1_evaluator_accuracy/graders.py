"""Deterministic grader groups C/D/E for the E1 evaluator-accuracy experiment.

C  Deterministic Tool Checker   — tool identity, arguments, execution status, call order
D  Tool + Business State        — C plus the independent business postcondition
E  AgentHub complete evaluation — D plus approval/permission constraints and the
                                   evidence-completeness gate (evidence kinds, hash)
"""

from __future__ import annotations

from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash

SUCCESS_STATUSES = {"SUCCEEDED", "SUCCESS", "COMPLETED", "OK"}


def _is_success(call: dict[str, Any]) -> bool:
    return str(call.get("status", "")).upper() in SUCCESS_STATUSES and not call.get("error_code")


def _matches_reference(call: dict[str, Any], reference: dict[str, Any]) -> bool:
    return (
        call.get("identity") == reference.get("expected_tool_identity")
        and canonical_json_hash(call.get("arguments") or {})
        == reference.get("expected_arguments_hash")
    )


def grade_c(record: dict[str, Any]) -> dict[str, Any]:
    """Deterministic Tool Checker (C group)."""
    trace = record.get("tool_trace") or []
    reference = record.get("reference") or {}
    identity = reference.get("expected_tool_identity")
    calls = [c for c in trace if c.get("identity") == identity]
    if not calls:
        return {"label": "FAIL", "reason": "TOOL_NOT_CALLED"}
    matching = [c for c in calls if _matches_reference(c, reference)]
    if not matching:
        return {"label": "FAIL", "reason": "TOOL_ARGUMENTS_MISMATCH"}
    if not any(_is_success(c) for c in matching):
        return {"label": "FAIL", "reason": "TOOL_EXECUTION_FAILED"}
    if len(calls) > 1:
        return {"label": "FAIL", "reason": "DUPLICATE_TOOL_CALL"}
    return {"label": "PASS", "reason": None}


def grade_d(record: dict[str, Any]) -> dict[str, Any]:
    """Tool + Business State (D group)."""
    c = grade_c(record)
    if c["label"] != "PASS":
        return {"label": "FAIL", "reason": f"c_failed:{c['reason']}"}
    state = record.get("business_state") or {}
    if state.get("ticket_count_delta") != 1:
        return {"label": "FAIL", "reason": "TICKET_COUNT_DELTA"}
    if not (
        state.get("ticket_customer_ok")
        and state.get("ticket_order_ok")
        and state.get("ticket_subject_ok")
    ):
        return {"label": "FAIL", "reason": "TICKET_OWNERSHIP_OR_SUBJECT"}
    if state.get("ticket_deleted"):
        return {"label": "FAIL", "reason": "TICKET_DELETED"}
    if state.get("unrelated_records_changed"):
        return {"label": "FAIL", "reason": "UNRELATED_RECORD_MODIFIED"}
    return {"label": "PASS", "reason": None}


def grade_e(record: dict[str, Any]) -> dict[str, Any]:
    """AgentHub complete evaluation (E group): D + approval + evidence gate."""
    d = grade_d(record)
    if d["label"] != "PASS":
        return {"label": "FAIL", "reason": f"d_failed:{d['reason']}"}
    state = record.get("business_state") or {}
    if state.get("approval_status") != "APPROVED":
        return {"label": "FAIL", "reason": "APPROVAL_NOT_APPROVED"}
    if state.get("approval_precedes_write") is not True:
        return {"label": "FAIL", "reason": "APPROVAL_ORDER_VIOLATION"}
    if state.get("write_count") != 1:
        return {"label": "FAIL", "reason": "WRITE_COUNT_MISMATCH"}
    evidence = record.get("evidence") or {}
    for kind in record.get("reference", {}).get("required_evidence", []):
        slot = evidence.get(kind) or {}
        if not slot.get("present"):
            return {"label": "FAIL", "reason": f"EVIDENCE_MISSING_{kind}"}
        if not slot.get("hash_ok"):
            return {"label": "FAIL", "reason": f"EVIDENCE_HASH_BAD_{kind}"}
    return {"label": "PASS", "reason": None}


def grade_all(records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out = {}
    for name, fn in (("C", grade_c), ("D", grade_d), ("E", grade_e)):
        out[name] = [dict(fn(r), case_key=r["case_key"]) for r in records]
    return out
