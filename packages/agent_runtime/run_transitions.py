"""Locked Run transitions. The calling application owns the row lock and commit."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from packages.agent_runtime.models import AgentRun


def owns_execution(run: AgentRun, owner: str | None, now: datetime) -> bool:
    expiry = run.execution_lease_expires_at
    return bool(owner and run.execution_owner == owner and expiry and expiry > now)


def uncertain_receipt(row: Mapping) -> bool:
    return row.get("attempt_status") in {"CANCELLED", "UNKNOWN", "UNKNOWN_OUTCOME"} or (
        row.get("dispatch_uncertain") is True
    )


def has_unknown_delegation(run: AgentRun, usage: Iterable[Mapping] = ()) -> bool:
    """The checkpoint column must be loaded together with the locked Run."""
    if any(row.get("source") == "research_subagent" and uncertain_receipt(row) for row in usage):
        return True
    checkpoint = getattr(run, "subtask_checkpoints", None)
    if not checkpoint:
        return False
    if not isinstance(checkpoint, Mapping):
        return True
    children = checkpoint.get("results", {})
    if not isinstance(children, Mapping):
        return True
    for child in children.values():
        if not isinstance(child, Mapping):
            return True
        trace = child.get("trace", {})
        if not isinstance(trace, Mapping) or trace.get("unknown") is True:
            return True
        receipts = child.get("receipts", ())
        if not isinstance(receipts, (list, tuple)) or any(
            not isinstance(row, Mapping) or uncertain_receipt(row) for row in receipts
        ):
            return True
    return False


def resume_wait(run: AgentRun, owner: str | None, approval_id: UUID, now: datetime) -> bool:
    if (
        run.status != "WAITING_APPROVAL"
        or run.waiting_approval_id != approval_id
        or not owns_execution(run, owner, now)
        or has_unknown_delegation(run)
    ):
        return False
    # Retain the consumed pointer until the replacement interrupt is durable.
    run.status = "RUNNING"
    run.event_log_complete = False
    return True


def apply_approval_state(
    run: AgentRun,
    *,
    status: str,
    failure_code: str | None,
    waiting_approval_id: UUID | None,
    resume_pending: bool,
    completed_at: datetime | None,
) -> None:
    """Project a verified decision without taking ownership of another transaction."""
    if has_unknown_delegation(run):
        if status != "NEEDS_ATTENTION" or not failure_code:
            failure_code = "UNKNOWN_OUTCOME"
        status = "NEEDS_ATTENTION"
        waiting_approval_id = None
        resume_pending = False
    run.status = status
    run.failure_code = failure_code
    run.waiting_approval_id = waiting_approval_id
    run.resume_pending = resume_pending
    run.completed_at = completed_at


def mark_terminal(run: AgentRun, status: str, failure_code: str | None, now: datetime) -> None:
    if status not in {"CANCELLED", "FAILED", "SUCCEEDED", "NEEDS_ATTENTION"}:
        raise ValueError("invalid terminal Run state")
    apply_approval_state(
        run,
        status=status,
        failure_code=failure_code,
        waiting_approval_id=None,
        resume_pending=False,
        completed_at=now,
    )


def request_cancel(run: AgentRun, *, claimed: bool, force: bool, now: datetime) -> None:
    """Cancellation never resolves an already uncertain action or delegation."""
    if run.status == "NEEDS_ATTENTION":
        return
    waiting = run.status == "WAITING_APPROVAL"
    if claimed and (force or run.status in {"SUCCEEDED", "FAILED", "CANCELLED"}):
        mark_terminal(run, "NEEDS_ATTENTION", "ACTION_RECONCILIATION_REQUIRED", now)
    elif run.status in {"RUNNING", "WAITING_APPROVAL", "CANCEL_REQUESTED"}:
        if force or (run.status == "WAITING_APPROVAL" and not claimed):
            mark_terminal(run, "CANCELLED", None, now)
        else:
            run.status = "CANCEL_REQUESTED"
    elif has_unknown_delegation(run):
        mark_terminal(run, "NEEDS_ATTENTION", "UNKNOWN_OUTCOME", now)
    if waiting and run.status in {"CANCELLED", "NEEDS_ATTENTION"}:
        # No resumer may consume a retired interrupt, even before its own finally.
        run.execution_owner = None
        run.execution_lease_expires_at = None
