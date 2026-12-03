"""Two-layer feature flags and online A/B guardrail evaluation (E6)."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class FeatureFlagDefinition:
    """One runtime feature flag with weighted variants and safe default fallback."""

    flag_key: str
    default_variant: str
    variants: tuple[tuple[str, int], ...]  # (variant_name, weight)
    ttl_seconds: float = 300.0
    build_enabled: bool = True

    def __post_init__(self) -> None:
        if not self.variants or any(weight < 0 for _, weight in self.variants):
            raise ValueError("variants must be non-empty with non-negative weights")
        if sum(weight for _, weight in self.variants) <= 0:
            raise ValueError("total variant weight must be positive")


class TwoLayerFeatureFlagClient:
    """Build-time + runtime feature flag client with TTL local cache fallback.

    When the remote flag provider fails, serves cached config if still within TTL;
    on cold start or expired cache, falls back immediately to ``default_variant``.
    """

    def __init__(
        self,
        defaults: Mapping[str, FeatureFlagDefinition],
        *,
        clock: Any = time.monotonic,
    ) -> None:
        self._defaults = dict(defaults)
        self._cache: dict[str, tuple[FeatureFlagDefinition, float]] = {}
        self._clock = clock

    def update_runtime_config(self, flag: FeatureFlagDefinition) -> None:
        self._cache[flag.flag_key] = (flag, float(self._clock()) + flag.ttl_seconds)

    def resolve_definition(
        self, flag_key: str, *, remote_unavailable: bool = False
    ) -> tuple[FeatureFlagDefinition, str]:
        now = float(self._clock())
        cached = self._cache.get(flag_key)
        if cached is not None:
            definition, expires_at = cached
            if now <= expires_at:
                return definition, "runtime_cache" if remote_unavailable else "runtime"
        default_def = self._defaults.get(flag_key)
        if default_def is None:
            raise KeyError(f"Unknown feature flag: {flag_key}")
        return default_def, "default_fallback"

    def assign(
        self,
        flag_key: str,
        *,
        assignment_unit_id: str,
        remote_unavailable: bool = False,
    ) -> dict[str, Any]:
        definition, source = self.resolve_definition(
            flag_key, remote_unavailable=remote_unavailable
        )
        if not definition.build_enabled:
            return {
                "flag_key": flag_key,
                "variant": definition.default_variant,
                "source": "build_disabled",
            }
        total_weight = sum(weight for _, weight in definition.variants)
        digest = hashlib.sha256(f"{flag_key}:{assignment_unit_id}".encode()).digest()
        bucket = int.from_bytes(digest[:8], "big") % total_weight
        cumulative = 0
        chosen = definition.default_variant
        for variant_name, weight in definition.variants:
            cumulative += weight
            if bucket < cumulative:
                chosen = variant_name
                break
        return {"flag_key": flag_key, "variant": chosen, "source": source}


@dataclass(frozen=True, slots=True)
class GuardrailRule:
    metric: str
    direction: str  # "HIGHER_IS_BETTER" | "LOWER_IS_BETTER"
    max_regression: float


def evaluate_ab_experiment(
    *,
    mechanism_metrics: Mapping[str, tuple[float, float]],
    goal_metrics: Mapping[str, tuple[float, float]],
    guardrail_metrics: Mapping[str, tuple[float, float]],
    guardrail_rules: Sequence[GuardrailRule],
    goal_directions: Mapping[str, str],
) -> dict[str, Any]:
    """Evaluate online A/B results separating mechanism, goal, and guardrail metrics.

    Each metric entry is ``(control_value, treatment_value)``.
    """

    mechanism_deltas = {
        name: {"control": c, "treatment": t, "delta": t - c}
        for name, (c, t) in mechanism_metrics.items()
    }
    goal_deltas: dict[str, dict[str, Any]] = {}
    any_goal_improved = False
    for name, (c, t) in goal_metrics.items():
        direction = goal_directions.get(name, "HIGHER_IS_BETTER")
        delta = t - c
        improved = delta > 0 if direction == "HIGHER_IS_BETTER" else delta < 0
        any_goal_improved = any_goal_improved or improved
        goal_deltas[name] = {
            "control": c,
            "treatment": t,
            "delta": delta,
            "direction": direction,
            "improved": improved,
        }

    guardrail_violations: list[dict[str, Any]] = []
    for rule in guardrail_rules:
        if rule.metric not in guardrail_metrics:
            guardrail_violations.append(
                {"metric": rule.metric, "reason": "guardrail_metric_missing"}
            )
            continue
        c, t = guardrail_metrics[rule.metric]
        regression = (c - t) if rule.direction == "HIGHER_IS_BETTER" else (t - c)
        if regression > rule.max_regression:
            guardrail_violations.append(
                {
                    "metric": rule.metric,
                    "control": c,
                    "treatment": t,
                    "regression": regression,
                    "max_regression": rule.max_regression,
                }
            )

    if guardrail_violations:
        decision = "STOP_AND_ROLLBACK"
    elif any_goal_improved:
        decision = "PROMOTE"
    else:
        decision = "HOLD"

    return {
        "decision": decision,
        "mechanism": mechanism_deltas,
        "goal": goal_deltas,
        "guardrail_violations": guardrail_violations,
    }


__all__ = [
    "FeatureFlagDefinition",
    "GuardrailRule",
    "TwoLayerFeatureFlagClient",
    "evaluate_ab_experiment",
]
