"""Unit tests for the E4 RAG end-to-end protocol scaffold."""

from __future__ import annotations

from benchmarks.experiments.e4_rag_e2e import (
    adaptive_feature_audit,
    analyze_candidates,
    funnel_diagnostic,
    protocol,
)
from benchmarks.experiments.e4_rag_e2e.mmr import R2_RELEVANCE_WEIGHT, mmr_top_k


def test_protocol_has_five_arms_and_required_metrics():
    assert set(protocol.ARMS) == {"R0", "R1", "R2", "R3", "R4"}
    assert len(protocol.ADAPTIVE_FEATURES) == 5
    assert len(protocol.REQUIRED_METRICS) == 7
    assert len(protocol.FUNNEL_STAGES) == 6
    assert protocol.GENERATION_CONFIG == {
        "model": "deepseek-v4.1-flash-1214", "temperature": 0,
        "enable_thinking": False, "max_tokens": 1024,
    }
    assert protocol.SELECTOR_CONFIG == protocol.GENERATION_CONFIG


def test_r2_mmr_avoids_redundancy_that_r1_keeps():
    ranked = [
        {"body": "alpha beta", "rerank_score": 7},
        {"body": "alpha beta", "rerank_score": 6},
        {"body": "gamma delta", "rerank_score": 3},
    ]

    assert mmr_top_k(ranked, relevance_weight=1.0, top_k=2) == ranked[:2]
    selected = mmr_top_k(ranked, relevance_weight=R2_RELEVANCE_WEIGHT, top_k=2)
    assert selected == [ranked[0], ranked[2]]


def test_adaptive_trigger_only_fires_on_hard_features():
    assert protocol.adaptive_trigger(
        {"topk_mean_similarity": 0.2, "rerank_score_entropy": 3.0,
         "rerank_score_gap": 2.0, "source_document_count": 1,
         "query_entity_coverage": 1.0},
        thresholds={},
    ) is False
    assert protocol.adaptive_trigger(
        {"topk_mean_similarity": 0.95, "rerank_score_entropy": 0.1,
         "rerank_score_gap": 0.05, "source_document_count": 12,
         "query_entity_coverage": 0.2},
        thresholds={"min_score": 2},
    ) is True


def test_candidate_pool_baseline_is_200_queries_three_hop_buckets():
    out = analyze_candidates.analyze()
    assert out["queries"] == 200
    assert sum(out["hops"].values()) == 200
    assert out["hops"]["4"] == 27
    assert out["funnel_4hop_complete"]["4"]["complete_evidence_set"] == 0.3333
    assert out["arms"]["heading_fill"]["complete_evidence_set"] == 0.8


def test_adaptive_feature_audit_covers_200_queries():
    out = adaptive_feature_audit.main()
    assert out["n"] == 200
    assert "rerank_score_entropy" in out["fields"]
    assert "query_entity_coverage" in out


def test_funnel_diagnostic_hop4_is_worst():
    out = funnel_diagnostic.main()
    assert out["by_hop"]["4"]["n"] == 27
    assert out["by_hop"]["4"]["arms"]["heading_fill"]["complete_evidence_set"] == 0.3333
    assert out["by_hop"]["2"]["arms"]["heading_fill"]["complete_evidence_set"] == 0.9474
