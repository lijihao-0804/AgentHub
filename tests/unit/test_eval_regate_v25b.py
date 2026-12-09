"""V2-5b unit: REGATE decision identity + unknown method rejection."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.release_gate import (
    RELEASE_GATE_METHOD_VERSION,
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


def test_v3_identity_binds_assessment_and_scoring_lineage() -> None:
    args = dict(
        _BASE,
        method_version=RELEASE_GATE_METHOD_VERSION,
        supersedes_decision_id=None,
        evidence_assessment_id=uuid4(),
        scoring_run_id=uuid4(),
    )
    first = regate_decision_identity(**args)
    changed_assessment = regate_decision_identity(
        **{**args, "evidence_assessment_id": uuid4()}
    )
    changed_scoring = regate_decision_identity(**{**args, "scoring_run_id": uuid4()})
    assert first != changed_assessment
    assert first != changed_scoring


def test_v2_identity_does_not_include_new_assessment_id() -> None:
    args = dict(
        _BASE,
        method_version="release_gate_v2",
        supersedes_decision_id=None,
        evidence_assessment_hash="a" * 64,
        scoring_run_id=uuid4(),
    )
    first = regate_decision_identity(**args, evidence_assessment_id=uuid4())
    second = regate_decision_identity(**args, evidence_assessment_id=uuid4())
    assert first == second
