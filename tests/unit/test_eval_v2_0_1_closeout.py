"""V2-0.1 CLOSE-01 (scoring_strategy type) + CLOSE-02 (gate transitional hash)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import release_gate as rg
from packages.evaluation.validation import validate_dataset_item


def _qa_item(scoring_strategy) -> dict:
    return {
        "case_key": "c1",
        "split": "DEV",
        "category": "KNOWLEDGE_QA",
        "input": {"question": "q"},
        "expected": {"answer": "a", "citations": [], "scoring_strategy": scoring_strategy},
        "tags": [],
        "source_provenance": {"source_kind": "manual", "source_id": "s1"},
        "ordinal": 0,
    }


@pytest.mark.parametrize("bad", [[], {}, 123, None, "UNKNOWN", 1.5, True])
def test_close01_scoring_strategy_type_is_422_not_typeerror(bad) -> None:
    with pytest.raises(AgentHubError) as exc:
        validate_dataset_item(_qa_item(bad))
    assert exc.value.code == "EVALUATION_DATASET_INVALID"
    assert exc.value.status_code == 422


@pytest.mark.parametrize("good", ["EXACT_MATCH", "NORMALIZED_MATCH"])
def test_close01_scoring_strategy_accepts_known(good) -> None:
    item = validate_dataset_item(_qa_item(good))
    assert item["expected"]["scoring_strategy"] == good


def _decision(method_version, decision_hash):
    return SimpleNamespace(
        comparison_hash="c" * 64,
        policy_hash="p" * 64,
        status="PASS",
        rule_results=[],
        reasons=[],
        method_version=method_version,
        decision_hash=decision_hash,
    )


def _hash(method_version):
    return rg._decision_hash_payload(
        comparison_hash="c" * 64,
        policy_hash="p" * 64,
        status="PASS",
        rule_results=[],
        reasons=[],
        method_version=method_version,
    )


def test_close02_legacy_null_version_verifies() -> None:
    rg._verify_decision_hash(_decision(None, _hash(None)))


def test_close02_transitional_v2_legacy_hash_verifies() -> None:
    # release_gate_v2 stored (FIX-14) but hashed with the legacy formula (pre-FIX-20).
    rg._verify_decision_hash(_decision(rg.RELEASE_GATE_METHOD_VERSION, _hash(None)))


def test_close02_current_v2_new_hash_verifies() -> None:
    rg._verify_decision_hash(
        _decision(rg.RELEASE_GATE_METHOD_VERSION, _hash(rg.RELEASE_GATE_METHOD_VERSION))
    )


def test_close02_tampered_hash_is_rejected() -> None:
    with pytest.raises(AgentHubError) as exc:
        rg._verify_decision_hash(_decision(rg.RELEASE_GATE_METHOD_VERSION, "deadbeef" * 8))
    assert exc.value.code == "RELEASE_GATE_DECISION_INTEGRITY_ERROR"


def test_close02_unknown_version_is_rejected_even_if_hash_matches() -> None:
    with pytest.raises(AgentHubError) as exc:
        rg._verify_decision_hash(_decision("release_gate_v999", _hash("release_gate_v999")))
    assert exc.value.code == "RELEASE_GATE_DECISION_INTEGRITY_ERROR"
