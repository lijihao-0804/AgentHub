"""Driver approval-decision resolution must not KeyError on unexpected approvals."""

from types import SimpleNamespace

import pytest

from packages.approvals import ApprovalDecisionStatus
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.drivers import _require_approval_decision


def _item(category: str, expected: dict):
    return SimpleNamespace(category=category, expected=expected)


def test_approval_case_approved() -> None:
    assert (
        _require_approval_decision(_item("APPROVAL", {"decision": "approved"}))
        is ApprovalDecisionStatus.APPROVED
    )


def test_approval_case_denied() -> None:
    assert (
        _require_approval_decision(_item("APPROVAL", {"decision": "DENIED"}))
        is ApprovalDecisionStatus.DENIED
    )


def test_non_approval_category_unexpected_approval_raises_contract_error() -> None:
    with pytest.raises(AgentHubError) as exc:
        _require_approval_decision(_item("TOOL", {}))
    assert exc.value.code == "EVALUATION_UNEXPECTED_APPROVAL_REQUIRED"


def test_approval_category_missing_decision_raises_contract_error() -> None:
    with pytest.raises(AgentHubError) as exc:
        _require_approval_decision(_item("APPROVAL", {}))
    assert exc.value.code == "EVALUATION_UNEXPECTED_APPROVAL_REQUIRED"
