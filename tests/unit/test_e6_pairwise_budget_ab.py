"""Unit tests for E6: Pairwise Ranking, Budget-Capability Curves & Online A/B Guardrails."""

from __future__ import annotations

from benchmarks.evaluation.studies.budget_curve import (
    compute_action_threshold_metrics,
    compute_budget_capability_curve,
)
from benchmarks.evaluation.studies.pairwise import (
    PairwiseMatch,
    compute_online_elo,
    fit_bradley_terry,
)
from packages.evaluation.online_experiment import (
    FeatureFlagDefinition,
    GuardrailRule,
    TwoLayerFeatureFlagClient,
    evaluate_ab_experiment,
)


def test_pairwise_online_elo_and_bradley_terry_ranking_with_both_bad() -> None:
    matches = [
        PairwiseMatch("model-a", "model-b", "A"),
        PairwiseMatch("model-a", "model-b", "A"),
        PairwiseMatch("model-a", "model-c", "A"),
        PairwiseMatch("model-b", "model-c", "A"),
        PairwiseMatch("model-b", "model-c", "BOTH_BAD"),
        PairwiseMatch("model-a", "model-c", "TIE"),
    ]
    elo = compute_online_elo(matches, k_factor=16.0)
    bt = fit_bradley_terry(matches)

    assert elo["both_bad_count"] == 1
    assert bt["both_bad_count"] == 1
    assert [row["model"] for row in elo["leaderboard"]] == ["model-a", "model-b", "model-c"]
    assert [row["model"] for row in bt["leaderboard"]] == ["model-a", "model-b", "model-c"]


def test_budget_capability_curve_and_action_threshold() -> None:
    trials = [
        {"total_tokens": 1200, "success": True},
        {"total_tokens": 3500, "success": True},
        {"total_tokens": 9000, "success": True},
        {"total_tokens": 9500, "success": False},
    ]
    curve = compute_budget_capability_curve(
        trials, budget_field="total_tokens", thresholds=[2000, 5000, 10000]
    )
    rates = [p["success_rate"] for p in curve["points"]]
    assert rates == [0.25, 0.5, 0.75]

    trajectories = [
        {
            "tool_calls": [
                {"identity": "read_file", "target": "a.py", "elapsed_ms": 100},
                {"identity": "read_file", "target": "b.py", "elapsed_ms": 200},
                {"identity": "edit_file", "target": "a.py", "elapsed_ms": 450},
            ]
        },
        {
            "tool_calls": [
                {"identity": "read_file", "target": "c.py", "elapsed_ms": 150},
                {"identity": "edit_file", "target": "c.py", "elapsed_ms": 350},
            ]
        },
    ]
    threshold = compute_action_threshold_metrics(
        trajectories, write_tool_names=frozenset({"edit_file"})
    )
    assert threshold["avg_tool_calls_before_first_write"] == 1.5
    assert threshold["avg_distinct_reads_before_first_write"] == 1.5
    assert threshold["avg_ms_to_first_write"] == 400.0


def test_two_layer_feature_flags_and_ab_guardrail_rollback() -> None:
    now = [100.0]
    default_flag = FeatureFlagDefinition(
        flag_key="plan_length_cap",
        default_variant="control",
        variants=(("control", 100),),
        ttl_seconds=60.0,
    )
    client = TwoLayerFeatureFlagClient({"plan_length_cap": default_flag}, clock=lambda: now[0])

    # Update runtime config to 50/50 split
    client.update_runtime_config(
        FeatureFlagDefinition(
            flag_key="plan_length_cap",
            default_variant="control",
            variants=(("control", 50), ("short_plan", 50)),
            ttl_seconds=60.0,
        )
    )
    # Deterministic assignment for same user even during remote outage within TTL
    a1 = client.assign("plan_length_cap", assignment_unit_id="user-42", remote_unavailable=True)
    a2 = client.assign("plan_length_cap", assignment_unit_id="user-42", remote_unavailable=True)
    assert a1["variant"] == a2["variant"]
    assert a1["source"] == "runtime_cache"

    # After TTL expires, falls back safely to default_variant
    now[0] = 200.0
    expired = client.assign(
        "plan_length_cap", assignment_unit_id="user-42", remote_unavailable=True
    )
    assert expired["variant"] == "control"
    assert expired["source"] == "default_fallback"

    # A/B guardrail stops rollout when success rate drops beyond tolerance despite cost savings
    rollback = evaluate_ab_experiment(
        mechanism_metrics={"plan_tokens": (800.0, 300.0)},
        goal_metrics={"session_cost_cny": (0.10, 0.07)},
        guardrail_metrics={"task_success_rate": (0.92, 0.85)},
        guardrail_rules=[GuardrailRule("task_success_rate", "HIGHER_IS_BETTER", 0.02)],
        goal_directions={"session_cost_cny": "LOWER_IS_BETTER"},
    )
    assert rollback["decision"] == "STOP_AND_ROLLBACK"
    assert len(rollback["guardrail_violations"]) == 1

    # When guardrail holds and cost drops, promote!
    promote = evaluate_ab_experiment(
        mechanism_metrics={"plan_tokens": (800.0, 450.0)},
        goal_metrics={"session_cost_cny": (0.10, 0.08)},
        guardrail_metrics={"task_success_rate": (0.92, 0.91)},
        guardrail_rules=[GuardrailRule("task_success_rate", "HIGHER_IS_BETTER", 0.02)],
        goal_directions={"session_cost_cny": "LOWER_IS_BETTER"},
    )
    assert promote["decision"] == "PROMOTE"
