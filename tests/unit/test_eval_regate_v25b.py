"""V2-5b unit: REGATE decision identity + unknown method rejection."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.release_gate import (
    regate_decision_identity,
    validate_gate_method_version,
)

_BASE = dict(
    comparison_hash="c" * 64,
    policy_hash="p" * 64,
    status="PASS",
    rule_results=[],
    reasons=[],
    evidence_assessment_hash="a" * 64,
)


def test_unknown_method_rejected() -> None:
    with pytest.raises(AgentHubError):
        validate_gate_method_version("bogus")
    with pytest.raises(AgentHubError):
        validate_gate_method_version(None)


def test_identity_idempotent_and_sensitive() -> None:
    prior = uuid4()
    args = dict(_BASE, method_version="release_gate_v2", supersedes_decision_id=prior)
    first = regate_decision_identity(**args)
    second = regate_decision_identity(**args)
    assert first == second  # idempotent for same inputs
    changed_method = regate_decision_identity(
        **_BASE, method_version="release_gate_v2", supersedes_decision_id=uuid4()
    )
    assert changed_method != first  # different supersedes -> different identity
    changed_assessment = regate_decision_identity(
        **{**_BASE, "evidence_assessment_hash": "b" * 64},
        method_version="release_gate_v2",
        supersedes_decision_id=prior,
    )
    assert changed_assessment != first
