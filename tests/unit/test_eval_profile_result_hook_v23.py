"""V2-3 hook: metrics_service.profile_result_for_case reduces a case via LEGACY profile."""

from __future__ import annotations

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.metrics_service import profile_result_for_case


def test_profile_result_hook_pass_and_fail() -> None:
    answer_hash = canonical_json_hash("Paris")
    good = profile_result_for_case(
        "KNOWLEDGE_QA",
        {"answer": "Paris", "answer_hash": answer_hash},
        {"answer_hash": answer_hash},
    )
    assert good["task_success"] == "PASS"
    assert good["status"] == "PASS"
    bad = profile_result_for_case(
        "KNOWLEDGE_QA",
        {"answer": "Paris", "answer_hash": answer_hash},
        {"answer_hash": canonical_json_hash("Rome")},
    )
    assert bad["task_success"] == "FAIL"
