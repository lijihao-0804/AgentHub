"""V2-2g unit: release gate require_verified evidence check."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.release_gate import EvaluationReleaseGateService

SVC = EvaluationReleaseGateService()


def _policy(**extra):
    return SVC._validate_policy(
        {"rules": [{"metric": "task_success", "rule": "MIN_VALUE", "threshold": 0}], **extra}
    )


def _assessment(integrity="VERIFIED", inference="REAL_REMOTE", planned=2, verified=2):
    return {
        "dimensions": {"evidence_integrity": integrity, "inference_origin": inference},
        "coverage": {"planned": planned, "verified": verified},
        "verified_level": "REAL_PROVIDER",
    }


def test_require_verified_missing_assessment_is_inconclusive() -> None:
    result = SVC._evaluate_evidence_verification(_policy(require_verified=True), None)
    assert result["status"] == "INCONCLUSIVE"
    assert result["reason"] == "evidence_assessment_missing"


def test_require_verified_pass() -> None:
    policy = _policy(
        require_verified=True,
        required_dimensions={"inference_origin": ["REAL_REMOTE", "REAL_LOCAL"]},
        min_verified_coverage=1.0,
    )
    result = SVC._evaluate_evidence_verification(policy, _assessment())
    assert result["status"] == "PASS"


def test_require_verified_integrity_fail() -> None:
    result = SVC._evaluate_evidence_verification(
        _policy(require_verified=True), _assessment(integrity="INCOMPLETE")
    )
    assert result["status"] == "FAIL" and result["reason"] == "evidence_not_verified"


def test_require_verified_dimension_fail() -> None:
    policy = _policy(
        require_verified=True,
        required_dimensions={"inference_origin": ["REAL_REMOTE"]},
    )
    result = SVC._evaluate_evidence_verification(policy, _assessment(inference="MOCK"))
    assert result["status"] == "FAIL"
    assert result["reason"] == "dimension_not_allowed:inference_origin"


def test_require_verified_coverage_inconclusive() -> None:
    result = SVC._evaluate_evidence_verification(
        _policy(require_verified=True, min_verified_coverage=1.0),
        _assessment(planned=2, verified=1),
    )
    assert result["status"] == "INCONCLUSIVE"
    assert result["reason"] == "evidence_coverage_insufficient"


def test_policy_without_require_verified_returns_none() -> None:
    assert SVC._evaluate_evidence_verification(_policy(), _assessment()) is None


def test_validate_policy_rejects_bad_coverage() -> None:
    with pytest.raises(AgentHubError):
        _policy(require_verified=True, min_verified_coverage=1.5)


def test_evaluate_blocks_release_when_evidence_missing() -> None:
    policy = _policy(require_verified=True)
    comparison = SimpleNamespace(status="COMPLETE", metrics={})
    # A normal rule will be INCONCLUSIVE (missing metric); evidence missing adds reason.
    status, results, reasons = SVC._evaluate(comparison, policy, run=None, statistics=None)
    assert status == "INCONCLUSIVE"
    assert any(item.get("metric") == "evidence_verification" for item in results)
    assert "evidence_verification:INCONCLUSIVE" in reasons
