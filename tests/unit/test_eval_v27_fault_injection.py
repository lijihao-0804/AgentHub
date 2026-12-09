"""V2-7 fault injection: gate decision integrity tamper detection."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.release_gate import (
    RELEASE_GATE_METHOD_VERSION,
    _decision_hash_payload,
    _verify_decision_hash,
    regate_decision_identity,
)


def _decision(**overrides):
    base = dict(
        comparison_hash="c" * 64,
        policy_hash="p" * 64,
        status="PASS",
        rule_results=[],
        reasons=[],
        method_version=RELEASE_GATE_METHOD_VERSION,
        supersedes_decision_id=None,
        evidence_assessment_id=None,
        evidence_assessment_hash=None,
        scoring_run_id=None,
        decision_hash=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_legacy_hash_tamper_detected() -> None:
    decision = _decision(method_version=None)
    decision.decision_hash = _decision_hash_payload(
        comparison_hash=decision.comparison_hash,
        policy_hash=decision.policy_hash,
        status=decision.status,
        rule_results=decision.rule_results,
        reasons=decision.reasons,
        method_version=None,
    )
    _verify_decision_hash(decision)  # intact ok
    decision.status = "FAIL"  # tamper after hash
    with pytest.raises(AgentHubError):
        _verify_decision_hash(decision)


def test_current_hash_binds_evidence_and_scoring_identity() -> None:
    decision = _decision()
    decision.evidence_assessment_id = "22222222-2222-2222-2222-222222222222"
    decision.evidence_assessment_hash = "a" * 64
    decision.scoring_run_id = "33333333-3333-3333-3333-333333333333"
    decision.decision_hash = regate_decision_identity(
        comparison_hash=decision.comparison_hash,
        policy_hash=decision.policy_hash,
        status=decision.status,
        rule_results=decision.rule_results,
        reasons=decision.reasons,
        method_version=RELEASE_GATE_METHOD_VERSION,
        supersedes_decision_id=None,
        evidence_assessment_id=decision.evidence_assessment_id,
        evidence_assessment_hash=decision.evidence_assessment_hash,
        scoring_run_id=decision.scoring_run_id,
    )
    _verify_decision_hash(decision)
    decision.scoring_run_id = "44444444-4444-4444-4444-444444444444"
    with pytest.raises(AgentHubError):
        _verify_decision_hash(decision)


def test_regate_hash_tamper_detected() -> None:
    decision = _decision(supersedes_decision_id="11111111-1111-1111-1111-111111111111")
    decision.decision_hash = regate_decision_identity(
        comparison_hash=decision.comparison_hash,
        policy_hash=decision.policy_hash,
        status=decision.status,
        rule_results=decision.rule_results,
        reasons=decision.reasons,
        method_version=RELEASE_GATE_METHOD_VERSION,
        supersedes_decision_id=decision.supersedes_decision_id,
        evidence_assessment_id=decision.evidence_assessment_id,
    )
    _verify_decision_hash(decision)
    decision.reasons = ["tampered"]
    with pytest.raises(AgentHubError):
        _verify_decision_hash(decision)


def test_unknown_method_rejected_on_verify() -> None:
    decision = _decision(method_version="bogus")
    with pytest.raises(AgentHubError):
        _verify_decision_hash(decision)
