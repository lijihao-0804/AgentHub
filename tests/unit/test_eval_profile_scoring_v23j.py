"""V2-3j unit: LEGACY profile scoring adapter preserves task success semantics."""

from __future__ import annotations

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.scoring import FAIL, PASS
from packages.evaluation.scoring.profile_scoring import score_legacy_case


def test_legacy_exact_match_case_passes() -> None:
    answer_hash = canonical_json_hash("Paris")
    result = score_legacy_case(
        "KNOWLEDGE_QA",
        {"answer": "Paris", "answer_hash": answer_hash},
        {"answer_hash": answer_hash},
    )
    assert result.task_success == PASS
    assert result.status == PASS


def test_legacy_wrong_answer_fails() -> None:
    result = score_legacy_case(
        "KNOWLEDGE_QA",
        {"answer": "Paris", "answer_hash": canonical_json_hash("Paris")},
        {"answer_hash": canonical_json_hash("London")},
    )
    assert result.task_success == FAIL
    assert result.status == FAIL
