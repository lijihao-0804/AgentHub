"""Offline preflight for a frozen E3b B0-versus-winner HOLDOUT protocol."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from benchmarks.experiments.e3_support_optimization.manifest import (
    CANDIDATES,
    EXPERIMENT,
)

MIN_HOLDOUT_ITEMS = 50
MAX_HOLDOUT_ITEMS = 100
MAX_EXPERIMENT_COST_CNY = Decimal("30")
BASELINE_LABEL = "B0"


def _error(code: str, field: str, expected: str) -> dict[str, str]:
    """Return safe diagnostics without copying untrusted values into the report."""
    return {"code": code, "field": field, "expected": expected}


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _check_manifest(manifest: Mapping[str, Any], errors: list[dict[str, str]]) -> None:
    if manifest.get("experiment") != EXPERIMENT:
        errors.append(_error("EXPERIMENT_MISMATCH", "manifest.experiment", EXPERIMENT))

    git_commit = manifest.get("git_commit")
    if (
        not isinstance(git_commit, str)
        or re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", git_commit) is None
    ):
        errors.append(
            _error(
                "INVALID_BUILD_SHA", "manifest.git_commit", "40- or 64-character hexadecimal SHA"
            )
        )

    for field in (
        "dataset_version",
        "model",
        "prompt_hash",
        "tool_schema_hash",
        "evaluator_version",
    ):
        value = manifest.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(_error("MISSING_FIELD", f"manifest.{field}", "non-empty string"))

    for field in ("prompt_hash", "tool_schema_hash"):
        value = manifest.get(field)
        if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
            errors.append(_error("INVALID_HASH", f"manifest.{field}", "SHA-256 hex digest"))

    if not isinstance(manifest.get("candidate_registry"), Mapping):
        errors.append(_error("MISSING_FIELD", "manifest.candidate_registry", "object"))
    elif manifest["candidate_registry"] != CANDIDATES:
        errors.append(
            _error(
                "CANDIDATE_REGISTRY_MISMATCH",
                "manifest.candidate_registry",
                "registered candidates",
            )
        )

    if not isinstance(manifest.get("split_policy"), str) or not manifest["split_policy"].strip():
        errors.append(_error("MISSING_FIELD", "manifest.split_policy", "non-empty string"))

    repetitions = manifest.get("repetitions")
    if type(repetitions) is not int or repetitions <= 0:
        errors.append(_error("INVALID_REPETITIONS", "manifest.repetitions", "positive integer"))


def _check_arms(
    arms: Mapping[str, Any],
    manifest: Mapping[str, Any],
    errors: list[dict[str, str]],
) -> str | None:
    candidate_label = manifest.get("holdout_candidate")
    if (
        not isinstance(candidate_label, str)
        or candidate_label == BASELINE_LABEL
        or candidate_label not in CANDIDATES
    ):
        errors.append(
            _error(
                "INVALID_HOLDOUT_CANDIDATE",
                "manifest.holdout_candidate",
                "registered non-baseline candidate",
            )
        )
        return None

    arm_labels = (BASELINE_LABEL, candidate_label)
    if set(arms) != set(arm_labels):
        errors.append(_error("ARM_SET_MISMATCH", "arms", "exactly B0 and frozen candidate"))
        return candidate_label

    parameters: dict[str, Mapping[str, Any]] = {}
    for label in arm_labels:
        arm = arms[label]
        if not isinstance(arm, Mapping):
            errors.append(_error("INVALID_ARM_METADATA", f"arms.{label}", "object"))
            continue
        resolved = arm.get("resolved_parameters")
        if not isinstance(resolved, Mapping) or not resolved:
            errors.append(
                _error(
                    "MISSING_RESOLVED_PARAMETERS",
                    f"arms.{label}.resolved_parameters",
                    "non-empty object",
                )
            )
            continue
        parameters[label] = resolved

    if set(parameters) == set(arm_labels):
        left, right = (parameters[label] for label in arm_labels)
        if set(left) != set(right):
            errors.append(
                _error("ARM_PARAMETER_MISMATCH", "resolved_parameters", "same fields for both arms")
            )
        else:
            for field in left:
                left_value = _decimal(left[field])
                right_value = _decimal(right[field])
                equal = (
                    left_value == right_value
                    if left_value is not None and right_value is not None
                    else left[field] == right[field]
                )
                if not equal:
                    errors.append(
                        _error(
                            "ARM_PARAMETER_MISMATCH",
                            f"resolved_parameters.{field}",
                            "same for both arms",
                        )
                    )
    return candidate_label


def _check_holdout(
    dataset: Mapping[str, Any],
    run_plan: Mapping[str, Any],
    manifest: Mapping[str, Any],
    errors: list[dict[str, str]],
) -> int | None:
    if dataset.get("status") != "PUBLISHED":
        errors.append(_error("DATASET_NOT_PUBLISHED", "dataset.status", "PUBLISHED"))
    if run_plan.get("split") != "HOLDOUT":
        errors.append(_error("SPLIT_MISMATCH", "run_plan.split", "HOLDOUT"))
    if run_plan.get("repetitions") != manifest.get("repetitions"):
        errors.append(
            _error("REPETITIONS_MISMATCH", "run_plan.repetitions", "manifest repetitions")
        )

    exposure_count = dataset.get("prior_holdout_exposure_count")
    if type(exposure_count) is not int or exposure_count != 0:
        errors.append(
            _error(
                "HOLDOUT_PREVIOUSLY_EXPOSED_OR_UNKNOWN",
                "dataset.prior_holdout_exposure_count",
                "known zero",
            )
        )

    version_id = dataset.get("dataset_version_id")
    if not isinstance(version_id, str) or not version_id.strip():
        errors.append(_error("MISSING_FIELD", "dataset.dataset_version_id", "published version ID"))
    content_hash = dataset.get("content_hash")
    if not isinstance(content_hash, str) or re.fullmatch(r"[0-9a-fA-F]{64}", content_hash) is None:
        errors.append(_error("INVALID_DATASET_HASH", "dataset.content_hash", "SHA-256 hex digest"))

    counts = dataset.get("split_counts")
    if not isinstance(counts, Mapping):
        errors.append(
            _error("MISSING_SPLIT_COUNTS", "dataset.split_counts", "aggregate split counts")
        )
        return None
    holdout_count = counts.get("HOLDOUT")
    if type(holdout_count) is not int:
        errors.append(_error("INVALID_SPLIT_COUNT", "dataset.split_counts.HOLDOUT", "integer"))
        return None
    if not MIN_HOLDOUT_ITEMS <= holdout_count <= MAX_HOLDOUT_ITEMS:
        errors.append(
            _error(
                "HOLDOUT_COUNT_OUT_OF_RANGE",
                "dataset.split_counts.HOLDOUT",
                f"{MIN_HOLDOUT_ITEMS}–{MAX_HOLDOUT_ITEMS}",
            )
        )
    return holdout_count


def _check_cost(run_plan: Mapping[str, Any], errors: list[dict[str, str]]) -> Decimal | None:
    cost = _decimal(run_plan.get("total_cost_cny"))
    if cost is None or cost < 0:
        errors.append(
            _error(
                "INVALID_EXPERIMENT_COST",
                "run_plan.total_cost_cny",
                "finite non-negative CNY amount",
            )
        )
        return None
    if cost > MAX_EXPERIMENT_COST_CNY:
        errors.append(
            _error("EXPERIMENT_COST_LIMIT_EXCEEDED", "run_plan.total_cost_cny", "at most 30 CNY")
        )
    return cost


def preflight_formal_protocol(
    manifest: Mapping[str, Any],
    arms: Mapping[str, Any],
    dataset: Mapping[str, Any],
    run_plan: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate structure, paired arm parameters, HOLDOUT exposure, and experiment cost.

    Inputs contain aggregate dataset metadata and the same per-arm resolved-parameter
    fields provided to the platform. Model values and generation settings are not fixed.
    Unknown HOLDOUT exposure fails closed, and error objects omit observed values.
    """
    errors: list[dict[str, str]] = []
    _check_manifest(manifest, errors)
    candidate_label = _check_arms(arms, manifest, errors)
    holdout_count = _check_holdout(dataset, run_plan, manifest, errors)
    total_cost = _check_cost(run_plan, errors)
    return {
        "ok": not errors,
        "errors": errors,
        "summary": (
            {
                "arms": [BASELINE_LABEL, candidate_label],
                "currency": "CNY",
                "selected_split": "HOLDOUT",
                "holdout_items": holdout_count,
                "repetitions": manifest["repetitions"],
                "total_cost_cny": str(total_cost),
            }
            if not errors
            else None
        ),
    }
