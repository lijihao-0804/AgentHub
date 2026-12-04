"""V2-3i: profile templates + runtime-end-to-end retrieval metrics."""

from __future__ import annotations

from packages.evaluation.scoring import (
    PROFILE_TEMPLATES,
    get_template,
    profile_config_hash,
    runtime_evidence_metrics,
)


def test_all_templates_validate_and_hash_stable() -> None:
    for name in PROFILE_TEMPLATES:
        config = get_template(name)
        assert profile_config_hash(config) == profile_config_hash(config)
        assert config["scorers"]


def test_fact_qa_has_required_scorer() -> None:
    config = get_template("FACT_QA")
    assert any(s["role"] == "REQUIRED" for s in config["scorers"])


def test_runtime_evidence_metrics_no_global_ranking() -> None:
    result = runtime_evidence_metrics(["c1", "x"], ["c1", "c2"])
    assert result["context_recall"] == 0.5
    assert result["context_precision"] == 0.5
    assert result["evidence_coverage"] == 0.0
    assert result["global_mrr"] is None  # no real runtime global ranking


def test_runtime_evidence_metrics_with_global_ranking() -> None:
    result = runtime_evidence_metrics(
        ["c1", "c2"], ["c1", "c2"], global_ranked=["x", "c2", "c1"]
    )
    assert result["evidence_coverage"] == 1.0
    assert result["global_mrr"] == 0.5


def test_runtime_evidence_metrics_empty_gold_is_na() -> None:
    result = runtime_evidence_metrics(["c1"], [])
    assert result["context_recall"] is None
    assert result["evidence_coverage"] is None
