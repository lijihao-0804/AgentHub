"""Unit tests for Wave 8 2WikiMultiHopQA scope builder and cost-aware Tier-3 routers."""

from __future__ import annotations

from benchmarks.experiments.e4_rag_e2e.wave8_2wiki_runner import parse_router_b_tier
from benchmarks.experiments.e4_rag_e2e.wave8_tier3_router import (
    ROUTER_A_FEATURES,
    ROUTER_B_FEATURES,
    CostAwareTier3Router,
    extract_tier3_features,
    select_best_router_cv,
)


def test_extract_tier3_features_is_leak_free_and_complete() -> None:
    cands = [
        {
            "chunk_id": f"q1::paragraph::{i}:0",
            "body": f"Passage {i} about Film Alpha and Director Beta.",
            "rerank_score": 5.0 - i * 0.5,
        }
        for i in range(10)
    ]
    fa = extract_tier3_features(
        "Which film has the director born earlier, Film Alpha or Film Gamma?", cands
    )
    assert set(fa) == set(ROUTER_A_FEATURES)
    assert fa["query_comparative_cue"] == 1.0
    assert fa["query_entity_count"] >= 2.0
    assert fa["rerank_score_std"] > 0.0

    fb = extract_tier3_features("Who is the director of Film Alpha?", cands, router_b_tier=3)
    assert set(fb) == set(ROUTER_B_FEATURES)
    assert fb["router_b_is_t3"] == 1.0
    assert fb["router_b_is_t1"] == 0.0


def test_parse_router_b_tier_handles_clean_and_noisy_outputs() -> None:
    assert parse_router_b_tier("1") == 1
    assert parse_router_b_tier("Tier 3") == 3
    assert parse_router_b_tier("2.") == 2
    assert parse_router_b_tier("") == 2
    assert parse_router_b_tier(None) == 2


def test_cost_aware_router_cv_selects_and_serializes_cleanly() -> None:
    rows = []
    for i in range(15):
        tier = i % 3
        feats = {k: 0.0 for k in ROUTER_A_FEATURES}
        feats["query_comparative_cue"] = 1.0 if tier == 2 else 0.0
        feats["top5_entity_coverage_gap"] = 0.8 if tier == 2 else (0.4 if tier == 1 else 0.0)
        f1 = (
            {"R1": 0.9, "R3": 0.9, "R6b": 0.9}
            if tier == 0
            else {"R1": 0.2, "R3": 0.9, "R6b": 0.9}
            if tier == 1
            else {"R1": 0.1, "R3": 0.3, "R6b": 0.95}
        )
        rows.append(
            {
                "query_id": f"q{i}",
                "group_id": f"g{i}",
                "features": feats,
                "f1": f1,
                "e2e_cost": {"R1": 0.002, "R3": 0.004, "R6b": 0.007},
            }
        )
    router, info = select_best_router_cv(rows, name="RouterA", feature_names=ROUTER_A_FEATURES)
    reloaded = CostAwareTier3Router.from_dict(router.to_dict())
    assert reloaded.to_dict() == router.to_dict()
    assert info["selected_cv"]["cv_f1"] >= 0.7
    assert reloaded.predict_arm(rows[0]["features"]) in {"R1", "R3", "R6b"}
