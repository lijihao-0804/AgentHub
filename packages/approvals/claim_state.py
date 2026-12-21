"""Action facts shared by claim, checkpoint validation and recovery under lock."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from packages.approvals.models import Approval


def never_claimed(action: Approval) -> bool:
    return (
        action.execution_status == "NOT_STARTED"
        and action.execution_attempt_count == 0
        and action.claimed_at is action.dispatch_started_at is action.executed_at is None
    )


def interrupt_claim(action: Approval) -> None:
    """Missing dispatch timestamps alone cannot rule out legacy external writes."""
    if action.execution_status == "CLAIMED":
        action.execution_status = "UNKNOWN_OUTCOME"
        action.failure_code = "ACTION_OUTCOME_UNKNOWN"
