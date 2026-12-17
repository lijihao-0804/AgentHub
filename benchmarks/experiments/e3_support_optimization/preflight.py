"""Offline preflight for a frozen E3b B0-versus-winner HOLDOUT protocol."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from benchmarks.experiments.e3_support_optimization.manifest import (
    EXPERIMENT,
    MAX_STEPS,
    MAX_TOKENS,
    MODEL,
    REPETITIONS,
    TEMPERATURE,
    build_manifest,
)

MIN_HOLDOUT_ITEMS = 50
MAX_HOLDOUT_ITEMS = 100
BASELINE_LABEL = "B0"
EXPECTED_PROVIDER = "openai-compatible"
MODEL_PARAMETER_FIELDS = (
    "provider",
    "model",
    "temperature",
    "max_steps",
    "max_tokens",
    "enable_thinking",
)
PRICE_FIELDS = (
    "input_price_per_1m",
    "output_price_per_1m",
    "cached_input_price_per_1m",
)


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


def _same_parameter(left: Any, right: Any, field: str) -> bool:
    if field in {"temperature", "max_tokens"}:
        left_number = _decimal(left)
        right_number = _decimal(right)
        return left_number is not None and left_number == right_number
    return left == right


def _check_manifest(manifest: Mapping[str, Any], errors: list[dict[str, str]]) -> None:
    expected = build_manifest(git_commit=str(manifest.get("git_commit") or ""))
    frozen_fields = (
        "experiment",
        "dataset_version",
        "model",
        "temperature",
        "enable_thinking",
        "max_tokens",
        "prompt_hash",
        "tool_schema_hash",
        "evaluator_version",
        "max_steps",
        "repetitions",
        "candidate_registry",
        "split_policy",
    )
    for field in frozen_fields:
        if manifest.get(field) != expected[field]:
            expected_value = {
                "experiment": EXPERIMENT,
                "model": MODEL,
                "temperature": str(TEMPERATURE),
                "enable_thinking": "false",
                "max_tokens": str(MAX_TOKENS),
                "max_steps": str(MAX_STEPS),
                "repetitions": str(REPETITIONS),
            }.get(field, "frozen E3 manifest value")
            errors.append(_error("MANIFEST_MISMATCH", field, expected_value))

    git_commit = manifest.get("git_commit")
    valid_sha = isinstance(git_commit, str) and re.fullmatch(
        r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", git_commit
    )
    if not valid_sha:
        errors.append(
            _error("INVALID_BUILD_SHA", "git_commit", "40- or 64-character hexadecimal SHA")
        )


def _check_arms(
    arms: Mapping[str, Any],
    manifest: Mapping[str, Any],
    errors: list[dict[str, str]],
) -> str | None:
    candidate_label = manifest.get("holdout_candidate")
    candidate_registry = manifest.get("candidate_registry")
    if (
        not isinstance(candidate_label, str)
        or candidate_label == BASELINE_LABEL
        or not isinstance(candidate_registry, Mapping)
        or candidate_label not in candidate_registry
    ):
        errors.append(
            _error(
                "INVALID_HOLDOUT_CANDIDATE",
                "manifest.holdout_candidate",
                "frozen non-baseline candidate",
            )
        )
        return None

    arm_labels = (BASELINE_LABEL, candidate_label)
    if set(arms) != set(arm_labels):
        errors.append(
            _error("ARM_SET_MISMATCH", "arms", f"exactly {BASELINE_LABEL} and frozen candidate")
        )
        return candidate_label

    parameters: dict[str, Mapping[str, Any]] = {}
    pricing: dict[str, Mapping[str, Any]] = {}
    for label in arm_labels:
        arm = arms[label]
        if not isinstance(arm, Mapping):
            errors.append(_error("INVALID_ARM_METADATA", f"arms.{label}", "object"))
            continue

        resolved = arm.get("resolved_parameters")
        prices = arm.get("pricing")
        if not isinstance(resolved, Mapping):
            errors.append(
                _error("MISSING_RESOLVED_PARAMETERS", f"arms.{label}.resolved_parameters", "object")
            )
            continue
        if not isinstance(prices, Mapping):
            errors.append(_error("MISSING_PRICING", f"arms.{label}.pricing", "object"))
            continue
        parameters[label] = resolved
        pricing[label] = prices

        for field in MODEL_PARAMETER_FIELDS:
            if field not in resolved:
                errors.append(
                    _error("MISSING_FIELD", f"arms.{label}.resolved_parameters.{field}", "required")
                )

        if resolved.get("model") != manifest.get("model"):
            errors.append(
                _error(
                    "MODEL_MISMATCH",
                    f"arms.{label}.resolved_parameters.model",
                    "manifest model",
                )
            )
        if resolved.get("provider") != EXPECTED_PROVIDER:
            errors.append(
                _error(
                    "PROVIDER_NOT_ALLOWED",
                    f"arms.{label}.resolved_parameters.provider",
                    EXPECTED_PROVIDER,
                )
            )
        if _decimal(resolved.get("temperature")) != _decimal(manifest.get("temperature")):
            errors.append(
                _error(
                    "PARAMETER_MISMATCH",
                    f"arms.{label}.resolved_parameters.temperature",
                    "manifest temperature",
                )
            )
        if resolved.get("max_steps") != manifest.get("max_steps"):
            errors.append(
                _error(
                    "PARAMETER_MISMATCH",
                    f"arms.{label}.resolved_parameters.max_steps",
                    "manifest max_steps",
                )
            )
        if _decimal(resolved.get("max_tokens")) != _decimal(manifest.get("max_tokens")):
            errors.append(
                _error("PARAMETER_MISMATCH", f"arms.{label}.resolved_parameters.max_tokens",
                       "manifest per-step output cap")
            )
        if resolved.get("enable_thinking") is not False:
            errors.append(
                _error(
                    "THINKING_MODE_MISMATCH",
                    f"arms.{label}.resolved_parameters.enable_thinking",
                    "false",
                )
            )

        for field in ("currency", "provider", "model", "input_price_per_1m", "output_price_per_1m"):
            if field not in prices:
                errors.append(_error("MISSING_FIELD", f"arms.{label}.pricing.{field}", "required"))

        if prices.get("currency") != "CNY":
            errors.append(
                _error("CURRENCY_NOT_CNY", f"arms.{label}.pricing.currency", "CNY")
            )
        if prices.get("provider") != resolved.get("provider"):
            errors.append(
                _error(
                    "PRICING_MODEL_MISMATCH",
                    f"arms.{label}.pricing.provider",
                    "resolved model provider",
                )
            )
        if prices.get("model") != resolved.get("model"):
            errors.append(
                _error(
                    "PRICING_MODEL_MISMATCH",
                    f"arms.{label}.pricing.model",
                    "resolved model",
                )
            )

        for field in PRICE_FIELDS:
            value = prices.get(field)
            if value is None and field == "cached_input_price_per_1m":
                continue
            number = _decimal(value)
            if number is None or number < 0:
                errors.append(
                    _error(
                        "INVALID_PRICE",
                        f"arms.{label}.pricing.{field}",
                        "finite non-negative number",
                    )
                )

    if set(parameters) == set(arm_labels):
        for field in MODEL_PARAMETER_FIELDS:
            values = [parameters[label].get(field) for label in arm_labels]
            if values[0] is None and values[1] is None:
                continue
            if not _same_parameter(values[0], values[1], field):
                errors.append(
                    _error(
                        "ARM_PARAMETER_MISMATCH",
                        f"resolved_parameters.{field}",
                        "same for baseline and frozen candidate",
                    )
                )

    if set(pricing) == set(arm_labels):
        for field in ("currency", "provider", "model", *PRICE_FIELDS):
            values = [pricing[label].get(field) for label in arm_labels]
            if values[0] is None and values[1] is None:
                continue
            equal = (
                _decimal(values[0]) == _decimal(values[1])
                if field in PRICE_FIELDS
                else values[0] == values[1]
            )
            if not equal:
                errors.append(
                    _error(
                        "ARM_PRICING_MISMATCH",
                        f"pricing.{field}",
                        "same for baseline and frozen candidate",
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


def preflight_formal_protocol(
    manifest: Mapping[str, Any],
    arms: Mapping[str, Any],
    dataset: Mapping[str, Any],
    run_plan: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate frozen E3b metadata without reading cases or contacting services.

    The manifest's ``holdout_candidate`` field freezes the E3a winner. The input
    contains only aggregate dataset metadata and resolved arm model/pricing projections.
    Error objects deliberately omit observed values.
    """
    errors: list[dict[str, str]] = []
    _check_manifest(manifest, errors)
    candidate_label = _check_arms(arms, manifest, errors)
    holdout_count = _check_holdout(dataset, run_plan, manifest, errors)
    return {
        "ok": not errors,
        "errors": errors,
        "summary": (
            {
                "arms": [BASELINE_LABEL, candidate_label],
                "currency": "CNY",
                "selected_split": "HOLDOUT",
                "holdout_items": holdout_count,
                "repetitions": REPETITIONS,
            }
            if not errors
            else None
        ),
    }
