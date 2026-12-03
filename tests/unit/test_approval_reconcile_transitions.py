"""Unit tests for the manual-reconciliation execution transitions."""

from __future__ import annotations

import pytest

from packages.approvals.contracts import (
    ApprovalExecutionStatus as E,
)
from packages.approvals.contracts import (
    ApprovalTransitionError,
    transition_execution,
)


def test_unknown_outcome_closes_to_confirmed_succeeded() -> None:
    assert transition_execution(E.UNKNOWN_OUTCOME, E.CONFIRMED_SUCCEEDED) == E.CONFIRMED_SUCCEEDED


def test_unknown_outcome_closes_to_confirmed_not_executed() -> None:
    assert (
        transition_execution(E.UNKNOWN_OUTCOME, E.CONFIRMED_NOT_EXECUTED)
        == E.CONFIRMED_NOT_EXECUTED
    )


def test_confirmed_states_are_terminal() -> None:
    for terminal in (E.CONFIRMED_SUCCEEDED, E.CONFIRMED_NOT_EXECUTED):
        for target in (
            E.CLAIMED,
            E.SUCCEEDED,
            E.FAILED,
            E.UNKNOWN_OUTCOME,
            E.CONFIRMED_SUCCEEDED,
            E.CONFIRMED_NOT_EXECUTED,
        ):
            with pytest.raises(ApprovalTransitionError):
                transition_execution(terminal, target)


def test_unknown_outcome_cannot_jump_to_success_without_reconcile() -> None:
    with pytest.raises(ApprovalTransitionError):
        transition_execution(E.UNKNOWN_OUTCOME, E.SUCCEEDED)
    with pytest.raises(ApprovalTransitionError):
        transition_execution(E.UNKNOWN_OUTCOME, E.CLAIMED)
