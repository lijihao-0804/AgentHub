"""Action facts shared by claim, checkpoint validation and recovery under lock."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from packages.core.canonical.json_hash import canonical_json_hash

if TYPE_CHECKING:
    from packages.approvals.models import Approval

MANUAL_OUTCOMES = frozenset({"CONFIRMED_NOT_EXECUTED", "CONFIRMED_SUCCEEDED"})
UNRESOLVED_ACTIONS = frozenset({"CLAIMED", "UNKNOWN_OUTCOME"})
RECOVERY_BLOCKERS = MANUAL_OUTCOMES | UNRESOLVED_ACTIONS


def never_claimed(action: Approval) -> bool:
    return (
        action.execution_status == "NOT_STARTED"
        and type(action.execution_attempt_count) is int
        and action.execution_attempt_count == 0
        and action.safe_result is None
        and action.failure_code is None
        and action.claimed_at is action.dispatch_started_at is action.executed_at is None
    )


def proves_no_dispatch(action: Approval) -> bool:
    """Require an intact action identity and positive evidence for a retired claim."""
    if (
        action.decision_status not in {"APPROVED", "DENIED", "EXPIRED", "CANCELLED"}
        or not action.logical_action_id
        or action.logical_action_id != action.idempotency_key
        or not action.tool_identity
        or not isinstance(action.canonical_arguments, dict)
        or action.safe_result is not None
    ):
        return False
    try:
        if canonical_json_hash(action.canonical_arguments) != action.canonical_args_hash:
            return False
    except (TypeError, ValueError):
        return False
    if never_claimed(action):
        return True
    decided, claimed, executed = action.decided_at, action.claimed_at, action.executed_at
    return (
        action.decision_status == "APPROVED"
        and action.execution_status == "FAILED"
        and action.failure_code == "ACTION_NOT_DISPATCHED"
        and type(action.execution_attempt_count) is int
        and action.execution_attempt_count == 1
        and action.dispatch_started_at is None
        and isinstance(claimed, datetime)
        and isinstance(executed, datetime)
        and claimed.utcoffset() is not None
        and executed.utcoffset() is not None
        and (
            decided is None
            or (
                isinstance(decided, datetime)
                and decided.utcoffset() is not None
                and decided <= claimed
            )
        )
        # All three timestamps are DB facts. A slower recovery worker is not
        # evidence against the ordering of the committed non-dispatch receipt.
        and claimed <= executed
    )


def interrupt_claim(action: Approval) -> None:
    """Missing dispatch timestamps alone cannot rule out legacy external writes."""
    if action.execution_status == "CLAIMED":
        action.execution_status = "UNKNOWN_OUTCOME"
        action.failure_code = "ACTION_OUTCOME_UNKNOWN"


def cancel_locked_decisions(rows: list[Approval], now: datetime) -> None:
    """Close only undecided proposals, without changing execution receipts."""
    for row in rows:
        if row.decision_status == "PENDING" and never_claimed(row):
            row.decision_status = "CANCELLED"
            row.decided_at = now
