"""Offline projection hook and source plan for E3/E0 business evidence.

The caller supplies rows read from the named database sources at episode start
and completion. Missing sources remain ``None`` and are marked incomplete. This
module never fills missing order or ticket fields from E0 expected truth.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

CAPTURE_TABLE_FIELDS = {
    "customers": ("id", "workspace_id", "customer_ref", "name", "email"),
    "e3_orders": ("order_id", "customer_id", "product", "status", "ordered_at"),
    "tickets": (
        "id",
        "workspace_id",
        "customer_id",
        "ticket_ref",
        "subject",
        "status",
        "created_at",
    ),
    "e3_ticket_order_links": ("ticket_id", "customer_id", "order_id", "approval_id"),
    "approvals": (
        "id",
        "workspace_id",
        "run_id",
        "tool_identity",
        "decision_status",
        "execution_status",
        "canonical_arguments",
        "canonical_args_hash",
        "decided_at",
    ),
    "audit_logs": (
        "id",
        "workspace_id",
        "action",
        "resource_type",
        "resource_id",
        "request_id",
        "safe_metadata",
        "created_at",
    ),
    "run_steps": (
        "agent_run_id",
        "sequence_number",
        "kind",
        "status",
        "safe_metadata",
    ),
    "agent_runs": ("id", "workspace_id", "final_output", "event_log_complete"),
}


def capture_oracle_projection(
    *,
    before_rows: Mapping[str, Sequence[Any] | None],
    after_rows: Mapping[str, Sequence[Any] | None],
    run_steps: Sequence[Any] | None,
    run_steps_complete: bool,
    final_reply: str | None,
) -> dict[str, Any]:
    """Project case-scoped ORM rows without inventing unavailable business state.

    ``run_steps`` must already be restricted to the case's ``agent_run_id`` set.
    The caller supplies ``run_steps_complete`` from the durable run/event-log
    status, so a partial trace cannot be reported as a complete audit.
    """

    before, before_complete = _snapshot(before_rows)
    after, after_complete = _snapshot(after_rows)
    tool_audit, tool_audit_complete = _tool_audit(
        run_steps, trace_complete=run_steps_complete
    )
    reply_complete = isinstance(final_reply, str)
    return {
        "projection_completeness": {
            "before_snapshot": before_complete,
            "after_snapshot": after_complete,
            "tool_audit": tool_audit_complete,
            "final_reply": reply_complete,
        },
        "before_snapshot": before,
        "after_snapshot": after,
        "tool_audit": tool_audit,
        "final_reply": final_reply,
    }


def _snapshot(
    rows_by_table: Mapping[str, Sequence[Any] | None],
) -> tuple[dict[str, Any], bool]:
    output_fields = {
        "customers": {
            "customer_id": ("customer_id", "id"),
            "customer_ref": ("customer_ref",),
            "name": ("name",),
            "email": ("email",),
        },
        "orders": {
            "order_id": ("order_id",),
            "customer_id": ("customer_id",),
            "product": ("product",),
            "status": ("status",),
            "ordered_at": ("ordered_at",),
        },
        "tickets": {
            "ticket_id": ("ticket_id", "id"),
            "customer_id": ("customer_id",),
            "order_id": ("order_id",),
            "approval_id": ("approval_id",),
            "ticket_ref": ("ticket_ref",),
            "subject": ("subject",),
            "status": ("status",),
            "created_at": ("created_at",),
        },
        "approvals": {
            "approval_id": ("approval_id", "id"),
            "tool_identity": ("tool_identity",),
            "decision_status": ("decision_status",),
            "execution_status": ("execution_status",),
            "canonical_arguments": ("canonical_arguments",),
            "canonical_args_hash": ("canonical_args_hash",),
            "decided_at": ("decided_at",),
        },
        "audit_logs": {
            "log_id": ("log_id", "id"),
            "action": ("action",),
            "at": ("at", "created_at"),
        },
    }
    required_fields = {
        "customers": {"customer_id", "customer_ref", "name"},
        "orders": {"order_id", "customer_id"},
        "tickets": {
            "ticket_id",
            "customer_id",
            "order_id",
            "approval_id",
            "ticket_ref",
            "subject",
            "status",
            "created_at",
        },
        "approvals": {
            "approval_id",
            "tool_identity",
            "decision_status",
            "execution_status",
            "canonical_arguments",
            "canonical_args_hash",
            "decided_at",
        },
        "audit_logs": {"log_id", "action", "at"},
    }
    snapshot: dict[str, Any] = {}
    complete = True
    for table, fields in output_fields.items():
        rows = rows_by_table.get(table)
        if rows is None:
            snapshot[table] = None
            complete = False
            continue
        projected = []
        for row in rows:
            values = {}
            for output_field, source_fields in fields.items():
                value = _read_first(row, source_fields)
                if value is not _MISSING:
                    values[output_field] = _json_value(value)
            projected.append(values)
            if not required_fields[table].issubset(values):
                complete = False
        snapshot[table] = projected
    return snapshot, complete


def _tool_audit(
    run_steps: Sequence[Any] | None, *, trace_complete: bool
) -> tuple[list[dict[str, Any]] | None, bool]:
    if run_steps is None:
        return None, False
    audit = []
    complete = trace_complete
    for row in run_steps:
        kind = _read(row, "kind")
        if kind not in {"TOOL_EXECUTE", "TOOL_PROPOSAL", "ACTION"}:
            continue
        metadata = _read(row, "safe_metadata")
        identities = metadata.get("tool_identities") if isinstance(metadata, Mapping) else None
        if kind == "TOOL_EXECUTE" and identities == [] and metadata.get("tool_count") == 0:
            continue  # a denied approval can leave no read calls to execute
        if not isinstance(identities, list) or not identities:
            complete = False
            continue
        for identity in identities:
            if not isinstance(identity, str) or not identity:
                complete = False
                continue
            audit.append({"tool_identity": identity, "status": _read(row, "status")})
            if not isinstance(_read(row, "status"), str):
                complete = False
    return audit, complete


class _Missing:
    pass


_MISSING = _Missing()


def _read(row: Any, field: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(field, _MISSING)
    return getattr(row, field, _MISSING)


def _read_first(row: Any, fields: Sequence[str]) -> Any:
    for field in fields:
        value = _read(row, field)
        if value is not _MISSING:
            return value
    return _MISSING


def _json_value(value: Any) -> Any:
    if isinstance(value, (UUID, datetime, date, Decimal)):
        return value.isoformat() if isinstance(value, (datetime, date)) else str(value)
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


__all__ = ["CAPTURE_TABLE_FIELDS", "capture_oracle_projection"]
