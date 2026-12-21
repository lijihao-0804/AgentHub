"""Budget-capability curves and model action-threshold metrics (E6)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from statistics import mean
from typing import Any


def compute_budget_capability_curve(
    trials: Sequence[Mapping[str, Any]],
    *,
    budget_field: str = "total_tokens",
    thresholds: Sequence[float],
) -> dict[str, Any]:
    """Compute cumulative task success rate across increasing resource budgets."""

    sorted_thresholds = sorted(float(t) for t in thresholds)
    total = len(trials)
    points: list[dict[str, Any]] = []
    for limit in sorted_thresholds:
        within = [
            trial
            for trial in trials
            if isinstance(trial.get(budget_field), (int, float))
            and float(trial[budget_field]) <= limit
        ]
        succeeded_within = sum(1 for trial in within if trial.get("success") is True)
        points.append(
            {
                "budget_limit": limit,
                "completed_within_budget": len(within),
                "succeeded_within_budget": succeeded_within,
                "success_rate": (succeeded_within / total) if total else None,
            }
        )
    return {
        "budget_field": budget_field,
        "total_trials": total,
        "points": points,
    }


def compute_action_threshold_metrics(
    trajectories: Sequence[Mapping[str, Any]],
    *,
    write_tool_names: frozenset[str],
) -> dict[str, Any]:
    """Measure model exploration-before-action threshold (Chapter 7 Exp 7-9)."""

    calls_before_write: list[int] = []
    distinct_reads_before_write: list[int] = []
    latencies_to_first_write: list[float] = []
    never_wrote = 0

    for traj in trajectories:
        calls = traj.get("tool_calls") or []
        first_write_idx = next(
            (
                idx
                for idx, call in enumerate(calls)
                if str(call.get("identity")) in write_tool_names
            ),
            None,
        )
        if first_write_idx is None:
            never_wrote += 1
            continue
        prior = calls[:first_write_idx]
        calls_before_write.append(len(prior))
        read_targets = {
            str(call.get("target") or call.get("identity"))
            for call in prior
            if str(call.get("identity")) not in write_tool_names
        }
        distinct_reads_before_write.append(len(read_targets))
        first_write_ms = calls[first_write_idx].get("elapsed_ms")
        if isinstance(first_write_ms, (int, float)):
            latencies_to_first_write.append(float(first_write_ms))

    return {
        "trajectory_count": len(trajectories),
        "trajectories_with_write": len(calls_before_write),
        "trajectories_without_write": never_wrote,
        "avg_tool_calls_before_first_write": (
            mean(calls_before_write) if calls_before_write else None
        ),
        "avg_distinct_reads_before_first_write": (
            mean(distinct_reads_before_write) if distinct_reads_before_write else None
        ),
        "avg_ms_to_first_write": (
            mean(latencies_to_first_write) if latencies_to_first_write else None
        ),
    }


__all__ = [
    "compute_action_threshold_metrics",
    "compute_budget_capability_curve",
]
