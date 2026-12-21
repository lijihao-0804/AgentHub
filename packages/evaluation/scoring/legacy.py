"""Legacy evaluator compatibility adapter (V2-3d).

Maps the existing per-category deterministic evaluators to a versioned LEGACY profile so old
results keep their exact meaning. Must reproduce `metrics.evaluate_*` outputs unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import metrics as m
from packages.evaluation.interactive_semantics import (
    INTERACTIVE_V2_1_EVALUATOR_VERSION,
    INTERACTIVE_V2_2_EVALUATOR_VERSION,
    INTERACTIVE_V2_EVALUATOR_VERSION,
    INTERACTIVE_V3_1_EVALUATOR_VERSION,
    INTERACTIVE_V3_EVALUATOR_VERSION,
    NATIVE_INTERACTIVE_EVALUATOR_VERSIONS,
)
from packages.evaluation.scoring.registry import validate_profile_config

_CATEGORY_EVALUATORS = {
    "KNOWLEDGE_QA": m.evaluate_knowledge_qa,
    "RETRIEVAL": m.evaluate_retrieval,
    "TOOL": m.evaluate_tool,
    "APPROVAL": m.evaluate_approval,
    "MULTI_STEP": m.evaluate_multi_step,
    "NO_ANSWER": m.evaluate_no_answer,
    "FAILURE": m.evaluate_failure,
    "INTERACTIVE": m.evaluate_interactive,
    "PREFIX": m.evaluate_prefix_regression,
    "CASE": m.evaluate_case,
    "FAITHFULNESS": m.evaluate_faithfulness,
    "ANSWER_QUALITY": m.evaluate_answer_quality,
}
_NATIVE_INTERACTIVE_EVALUATORS = {
    INTERACTIVE_V2_EVALUATOR_VERSION: m.evaluate_interactive_v2,
    INTERACTIVE_V2_1_EVALUATOR_VERSION: m.evaluate_interactive_v2_1,
    INTERACTIVE_V2_2_EVALUATOR_VERSION: m.evaluate_interactive_v2_2,
    INTERACTIVE_V3_EVALUATOR_VERSION: m.evaluate_interactive_v3,
    INTERACTIVE_V3_1_EVALUATOR_VERSION: m.evaluate_interactive_v3_1,
}


def evaluate_legacy_category(
    category: str,
    expected: Mapping[str, Any],
    observation: Mapping[str, Any],
    *,
    interactive_version: str | None = None,
) -> dict[str, Any]:
    """Return the exact legacy metric dict for a category (compatibility contract)."""
    if interactive_version not in {
        None,
        "v1",
        "v2",
        *NATIVE_INTERACTIVE_EVALUATOR_VERSIONS,
    }:
        raise ValueError(f"UNSUPPORTED_INTERACTIVE_VERSION:{interactive_version}")
    evaluator = _CATEGORY_EVALUATORS.get(category)
    if evaluator is None:
        raise ValueError(f"UNKNOWN_CATEGORY:{category}")
    if category == "INTERACTIVE" and interactive_version in _NATIVE_INTERACTIVE_EVALUATORS:
        return _NATIVE_INTERACTIVE_EVALUATORS[interactive_version](expected, observation)
    return evaluator(expected, observation)


def legacy_profile_config(
    category: str, *, interactive_version: str | None = None
) -> dict[str, Any]:
    if interactive_version not in {None, *NATIVE_INTERACTIVE_EVALUATOR_VERSIONS}:
        raise ValueError(f"UNSUPPORTED_INTERACTIVE_VERSION:{interactive_version}")
    scorer: dict[str, Any] = {
        "id": f"legacy:{category}",
        "type": "LEGACY_EVALUATOR",
        "role": "REQUIRED",
        "version": "legacy-v1",
    }
    if category == "INTERACTIVE" and interactive_version in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS:
        scorer["version"] = interactive_version
    return validate_profile_config(
        {
            "scorers": [scorer],
            "quality_weights": {},
        }
    )


def validate_profile_interactive_manifest(
    profile_config: Mapping[str, Any],
    evaluator_manifest: Mapping[str, Any] | None,
) -> None:
    """Keep legacy profile scoring consistent with the experiment's frozen version."""

    if not isinstance(evaluator_manifest, Mapping):
        return
    versions = evaluator_manifest.get("evaluator_versions")
    if not isinstance(versions, Mapping):
        return
    manifest_version = versions.get("interactive-evaluator")
    if manifest_version is None:
        return
    if manifest_version in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS:
        expected_scorer_version = manifest_version
    elif manifest_version in {"v1", "v2"}:
        expected_scorer_version = "legacy-v1"
    else:
        raise AgentHubError(
            "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
            "The frozen interactive evaluator version is unsupported.",
            409,
        )

    scorers = profile_config.get("scorers")
    if not isinstance(scorers, Sequence) or isinstance(scorers, (str, bytes)):
        scorers = ()
    if manifest_version == INTERACTIVE_V2_2_EVALUATOR_VERSION and not any(
        isinstance(s, Mapping)
        and s.get("type") == "LEGACY_EVALUATOR"
        and s.get("role") == "REQUIRED"
        and s.get("version") == manifest_version
        for s in scorers
    ):
        raise AgentHubError(
            "EVALUATION_PROFILE_EVALUATOR_VERSION_MISMATCH",
            "Interactive v2.2 requires a matching REQUIRED interactive scorer.",
            409,
        )
    for scorer in scorers:
        if not isinstance(scorer, Mapping) or scorer.get("type") != "LEGACY_EVALUATOR":
            continue
        actual_version = str(scorer.get("version") or "legacy-v1")
        if actual_version != expected_scorer_version:
            raise AgentHubError(
                "EVALUATION_PROFILE_EVALUATOR_VERSION_MISMATCH",
                "The evaluation profile's legacy interactive scorer does not match "
                "the experiment manifest.",
                409,
            )
