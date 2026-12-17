"""E4 RAG end-to-end protocol: R0-R4 arms and the adaptive-trigger feature list."""

from __future__ import annotations

from typing import Any

from benchmarks.experiments.bailian_protocol import (
    BAILIAN_ENABLE_THINKING,
    BAILIAN_MODEL,
    BAILIAN_TEMPERATURE,
)

ARMS: dict[str, dict[str, Any]] = {
    "R0": {"name": "BGE baseline", "retrieval": "plain_small", "selection": "none",
           "llm_extra": False},
    "R1": {"name": "qwen3-rerank", "retrieval": "rerank", "selection": "top-k", "llm_extra": False},
    "R2": {"name": "qwen3-rerank + MMR", "retrieval": "rerank",
           "selection": "mmr(lambda tuned on dev)", "llm_extra": False},
    "R3": {"name": "qwen3-rerank + LLM complementary evidence", "retrieval": "rerank",
           "selection": "llm_complement", "llm_extra": True, "enable_thinking": False},
    "R4": {"name": "qwen3-rerank + adaptive complementary evidence", "retrieval": "rerank",
           "selection": "adaptive_llm_complement", "llm_extra": "conditional"},
}

ADAPTIVE_FEATURES = (
    "topk_mean_similarity",
    "rerank_score_entropy",
    "rerank_score_gap",
    "source_document_count",
    "query_entity_coverage",
)

GENERATION_CONFIG = {
    "model": BAILIAN_MODEL,
    "temperature": BAILIAN_TEMPERATURE,
    "enable_thinking": BAILIAN_ENABLE_THINKING,
    "max_tokens": 512,
}

SELECTOR_CONFIG = {**GENERATION_CONFIG, "max_tokens": 768}

FIXED_GENERATION = {
    **GENERATION_CONFIG,
    "answer_format": '{"answer": "...", "unanswerable": false, "cited_chunk_ids": ["..."]}',
}

# Metrics the E4 report must carry.
REQUIRED_METRICS = (
    "visible_evidence_recall",
    "complete_evidence_coverage",
    "answer_em",
    "answer_f1",
    "extra_llm_call_share",
    "p95_latency_ms",
    "cost_per_item_cny",
)

# 4-hop funnel stages to report.
FUNNEL_STAGES = (
    "raw_corpus",
    "candidate_recall",
    "rerank_keep",
    "policy_selected",
    "context_delivered",
    "model_used",
)


def adaptive_trigger(features: dict[str, float], *, thresholds: dict[str, float]) -> bool:
    """Boolean runtime-visible risk score: only complex/redundant-risk items trigger LLM."""
    score = 0.0
    score += 1.0 if features.get("topk_mean_similarity", 0) >= thresholds.get("sim_hi", 0.9) else 0
    score += 1.0 if features.get("rerank_score_entropy", 0) <= thresholds.get("ent_lo", 0.5) else 0
    score += 1.0 if features.get("rerank_score_gap", 0) <= thresholds.get("gap_lo", 0.2) else 0
    score += 1.0 if features.get("source_document_count", 0) >= thresholds.get("docs_hi", 8) else 0
    score += 1.0 if features.get("query_entity_coverage", 1) <= thresholds.get("cov_lo", 0.5) else 0
    return score >= thresholds.get("min_score", 2)
