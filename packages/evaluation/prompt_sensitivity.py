"""System prompt dynamic expansion snapshots & sensitivity evaluation (E5)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import mean
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash


@dataclass(frozen=True, slots=True)
class PromptSnapshot:
    """Immutable snapshot of a dynamically rendered system prompt."""

    code_version: str
    config_hash: str
    rendered_text: str
    snapshot_hash: str
    explicit_variables: dict[str, str]

    def to_metadata(self) -> dict[str, Any]:
        return {
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "snapshot_hash": self.snapshot_hash,
            "explicit_variables": dict(sorted(self.explicit_variables.items())),
        }


def render_prompt_snapshot(
    template: str,
    *,
    variables: Mapping[str, Any],
    code_version: str,
    config_hash: str,
) -> PromptSnapshot:
    """Deterministically expand a prompt template with explicit dynamic inputs."""

    normalized_vars = {str(k): str(v) for k, v in sorted(variables.items())}
    rendered = template
    for key, value in normalized_vars.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    snapshot_hash = canonical_json_hash(
        {
            "code_version": code_version,
            "config_hash": config_hash,
            "rendered_text": rendered,
        }
    )
    return PromptSnapshot(
        code_version=code_version,
        config_hash=config_hash,
        rendered_text=rendered,
        snapshot_hash=snapshot_hash,
        explicit_variables=normalized_vars,
    )


def generate_section_order_perturbations(
    sections: Sequence[tuple[str, str]],
) -> list[dict[str, str]]:
    """Generate deterministic prompt order perturbations for sensitivity testing."""

    if len(sections) < 2:
        joined = "\n\n".join(text for _, text in sections)
        return [{"variant_id": "original", "text": joined}]

    variants = [
        {
            "variant_id": "original",
            "text": "\n\n".join(text for _, text in sections),
        },
        {
            "variant_id": "reversed",
            "text": "\n\n".join(text for _, text in reversed(sections)),
        },
    ]
    rotated = [*sections[1:], sections[0]]
    variants.append(
        {
            "variant_id": "rotated_1",
            "text": "\n\n".join(text for _, text in rotated),
        }
    )
    return variants


def summarize_prompt_sensitivity(
    variant_scores: Mapping[str, float],
    *,
    spread_threshold: float = 0.10,
) -> dict[str, Any]:
    """Measure score spread across equivalent prompt perturbations."""

    if not variant_scores:
        return {
            "variant_count": 0,
            "mean_score": None,
            "min_score": None,
            "max_score": None,
            "score_spread": None,
            "is_prompt_sensitive": False,
        }
    values = list(variant_scores.values())
    spread = max(values) - min(values)
    best_variant = max(variant_scores.items(), key=lambda item: item[1])[0]
    worst_variant = min(variant_scores.items(), key=lambda item: item[1])[0]
    return {
        "variant_count": len(values),
        "mean_score": mean(values),
        "min_score": min(values),
        "max_score": max(values),
        "score_spread": spread,
        "spread_threshold": spread_threshold,
        "is_prompt_sensitive": spread >= spread_threshold,
        "best_variant": best_variant,
        "worst_variant": worst_variant,
    }


__all__ = [
    "PromptSnapshot",
    "generate_section_order_perturbations",
    "render_prompt_snapshot",
    "summarize_prompt_sensitivity",
]
