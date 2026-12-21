"""Unit tests for E5: KV-Friendly Context Cache Cost Metrics & Prompt Sensitivity."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from benchmarks.evaluation.studies.kv_cache_eval import (
    KVCacheExperimentArm,
    TokenPricing,
    TurnUsageRecord,
    build_arm_messages,
    compare_kv_arms,
    summarize_arm,
)
from benchmarks.evaluation.studies.prompt_sensitivity import (
    generate_section_order_perturbations,
    render_prompt_snapshot,
    summarize_prompt_sensitivity,
)
from packages.evaluation.foundation_metrics import foundation_metrics
from packages.evaluation.metrics import MetricStatus


def test_foundation_metrics_computes_cache_hit_rate_reasoning_and_visible_ttft() -> None:
    rows = [
        (
            SimpleNamespace(
                input_tokens=1000,
                cached_tokens=700,
                cost_amount=Decimal("0.002"),
                cost_currency="CNY",
                observation={
                    "driver_kind": "controlled",
                    "business_outcome": {"status": "AVAILABLE", "success": True},
                    "timing": {
                        "server_ttft_ms": 120,
                        "first_visible_answer_ms": 480,
                        "reasoning_tokens": 150,
                    },
                },
            ),
            None,
            None,
        ),
        (
            SimpleNamespace(
                input_tokens=1000,
                cached_tokens=500,
                cost_amount=Decimal("0.003"),
                cost_currency="CNY",
                observation={
                    "driver_kind": "controlled",
                    "business_outcome": {"status": "AVAILABLE", "success": True},
                    "timing": {
                        "server_ttft_ms": 140,
                        "first_visible_answer_ms": 520,
                        "reasoning_tokens": 250,
                    },
                },
            ),
            None,
            None,
        ),
    ]
    metrics = foundation_metrics(rows)
    assert metrics["prompt_cache_hit_rate"].status == MetricStatus.AVAILABLE
    assert metrics["prompt_cache_hit_rate"].value == 0.6  # (700 + 500) / 2000
    assert metrics["uncached_input_tokens"].value == 800
    assert metrics["reasoning_tokens"].value == 400
    assert metrics["first_visible_answer_p50_ms"].status == MetricStatus.AVAILABLE
    assert metrics["first_visible_answer_p50_ms"].value >= 480


def test_kv_cache_4_arm_comparison_and_compression_paradox_detection() -> None:
    # Pricing modeled on typical 10x cache discount (e.g. input=2.0, cached=0.2, output=3.0 CNY/1M)
    pricing = TokenPricing(
        currency="CNY",
        input_price_per_1m=Decimal("2.0"),
        cached_input_price_per_1m=Decimal("0.2"),
        output_price_per_1m=Decimal("3.0"),
    )

    baseline = summarize_arm(
        KVCacheExperimentArm.UNSTABLE_PREFIX_FULL_HISTORY,
        [TurnUsageRecord(1, 20000, 0, 2000)],
        pricing,
    )
    stable_only = summarize_arm(
        KVCacheExperimentArm.STABLE_PREFIX_ONLY,
        [TurnUsageRecord(1, 20000, 15000, 2000)],
        pricing,
    )
    # Chapter 7 Experiment 7-10 paradox: compression cuts total input to 15000,
    # but invalidates prefix cache so uncached tokens jump from 5000 to 9000!
    stable_and_compress = summarize_arm(
        KVCacheExperimentArm.STABLE_PREFIX_AND_COMPRESS,
        [TurnUsageRecord(1, 15000, 6000, 2000)],
        pricing,
    )

    report = compare_kv_arms([baseline, stable_only, stable_and_compress])
    assert report["compression_broke_cache"] is True
    assert report["best_arm"] == KVCacheExperimentArm.STABLE_PREFIX_ONLY.value
    stable_row = next(r for r in report["arms"] if r["arm"] == "stable_prefix_only")
    assert stable_row["cache_hit_rate"] == 0.75
    assert stable_row["savings_vs_baseline_pct"] > 50.0


def test_build_arm_messages_enforces_prefix_stability_and_compression() -> None:
    history = [("A" * 200, "B" * 200), ("recent user", "recent assistant")]
    m_stable_t1 = build_arm_messages(
        arm=KVCacheExperimentArm.STABLE_PREFIX_ONLY,
        base_system_prompt="System rules.",
        turn_index=1,
        history_turns=history,
        current_user_turn="Next",
    )
    m_stable_t2 = build_arm_messages(
        arm=KVCacheExperimentArm.STABLE_PREFIX_ONLY,
        base_system_prompt="System rules.",
        turn_index=2,
        history_turns=history,
        current_user_turn="Next",
    )
    assert m_stable_t1[0].content == m_stable_t2[0].content

    m_unstable_t1 = build_arm_messages(
        arm=KVCacheExperimentArm.UNSTABLE_PREFIX_FULL_HISTORY,
        base_system_prompt="System rules.",
        turn_index=1,
        history_turns=history,
        current_user_turn="Next",
    )
    m_unstable_t2 = build_arm_messages(
        arm=KVCacheExperimentArm.UNSTABLE_PREFIX_FULL_HISTORY,
        base_system_prompt="System rules.",
        turn_index=2,
        history_turns=history,
        current_user_turn="Next",
    )
    assert m_unstable_t1[0].content != m_unstable_t2[0].content

    m_comp = build_arm_messages(
        arm=KVCacheExperimentArm.STABLE_PREFIX_AND_COMPRESS,
        base_system_prompt="System rules.",
        turn_index=2,
        history_turns=history,
        current_user_turn="Next",
        compress_max_chars=50,
    )
    assert "[compressed]" in m_comp[1].content
    assert m_comp[3].content == "recent user"  # most recent turn stays uncompressed


def test_prompt_snapshot_and_sensitivity_summary() -> None:
    snap1 = render_prompt_snapshot(
        "Date={{date}}; Policy={{policy}}",
        variables={"policy": "strict", "date": "2026-12-01"},
        code_version="abc123",
        config_hash="cfg1",
    )
    snap2 = render_prompt_snapshot(
        "Date={{date}}; Policy={{policy}}",
        variables={"date": "2026-12-01", "policy": "strict"},
        code_version="abc123",
        config_hash="cfg1",
    )
    assert snap1.snapshot_hash == snap2.snapshot_hash
    assert snap1.rendered_text == "Date=2026-12-01; Policy=strict"

    variants = generate_section_order_perturbations(
        [("rules", "Follow rules."), ("tools", "Use tools."), ("style", "Be concise.")]
    )
    assert len(variants) == 3

    summary = summarize_prompt_sensitivity(
        {"original": 0.90, "reversed": 0.72, "rotated_1": 0.85},
        spread_threshold=0.10,
    )
    assert summary["is_prompt_sensitive"] is True
    assert summary["best_variant"] == "original"
    assert summary["worst_variant"] == "reversed"
