"""Integrity checks for optional execution metrics. Never rescore stored observations."""

from collections import Counter
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.execution_contract import (
    METRIC_NAMES,
    VERSION,
    frozen_execution_outcome_version,
)
from packages.evaluation.metrics import MetricDirection, MetricStatus


def _invalid_metrics():
    raise AgentHubError(
        "EVALUATION_METRICS_INTEGRITY_ERROR",
        "Execution metrics do not match their frozen plan.",
        409,
    )


def _contract_item(item):
    return item.category in ("TOOL", "MULTI_STEP", "INTERACTIVE") and (
        "execution_contract" in item.expected
    )


async def verify_execution_binding(session, run, experiment, *, items=None, planned=None):
    """After verify_run_manifest, check the optional pin against the selected population.

    An already loaded, complete re-score population includes even failed trials.
    For partial history use the same scoped EXISTS as experiment creation.
    """
    from packages.evaluation.experiments import _split_has_execution_contract

    try:
        version = frozen_execution_outcome_version(experiment.evaluator_manifest)
        spec = experiment.spec_json
        dataset = spec.get("dataset")
        if (
            getattr(experiment, "dataset_version_id", run.dataset_version_id)
            != run.dataset_version_id
            or getattr(experiment, "split", run.split) != run.split
            or spec.get("split", run.split) != run.split
            or (
                isinstance(dataset, Mapping)
                and "version_id" in dataset
                and dataset["version_id"] != str(run.dataset_version_id)
            )
        ):
            raise ValueError
        if items is not None and any(
            getattr(item, "dataset_version_id", run.dataset_version_id) != run.dataset_version_id
            or getattr(item, "split", run.split) != run.split
            for item in items
        ):
            raise ValueError
        if items is not None and len({item.id for item in items}) == planned:
            selected = any(_contract_item(item) for item in items)
        else:
            selected = await _split_has_execution_contract(
                session, run.workspace_id, run.dataset_version_id, run.split
            )
        if type(selected) is not bool or version != (VERSION if selected else None):
            raise ValueError
    except ValueError:
        raise AgentHubError(
            "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
            "The execution evaluator differs from the frozen split.",
            409,
        ) from None


def verify_execution_trial(item, metrics):
    """Validate before averaging can hide a missing or differently versioned repetition."""
    required = _contract_item(item)
    for name in METRIC_NAMES:
        if (name in metrics) != required or (
            required and (metrics[name].name != name or metrics[name].evaluator_version != VERSION)
        ):
            _invalid_metrics()


def _matches_numbers(row):
    """The JSON projection keeps full precision, SQL numeric columns keep 12 places."""
    for field in ("value", "numerator", "denominator"):
        if field not in row.details:
            return False
        projected, stored = row.details[field], getattr(row, field)
        if projected is None:
            if stored is not None:
                return False
            continue
        try:
            rounded = Decimal(str(projected)).quantize(Decimal("1e-12"), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return False
        if not rounded.is_finite() or rounded != stored:
            return False
    return True


def _matches_coverage(row, planned):
    inner = row.details.get("details")
    counts = inner.get("execution_coverage") if isinstance(inner, Mapping) else None
    if (
        not isinstance(counts, Mapping)
        or counts.keys() != {"planned", "available", "missing", "not_applicable"}
        or not all(type(v) is int and v >= 0 for v in counts.values())
        or counts["planned"] != planned
        or counts["available"] + counts["missing"] + counts["not_applicable"] != planned
        or type(row.sample_count) is not int
        or not 0 <= row.sample_count <= counts["available"]
    ):
        return False
    if counts["available"]:
        return row.status == MetricStatus.AVAILABLE and row.sample_count > 0
    if counts["missing"]:
        return row.status == MetricStatus.NOT_AVAILABLE
    return row.status == MetricStatus.NOT_APPLICABLE


def verify_execution_rows(manifest, cases, records):
    """Every applicable scope has all three rows, including unavailable metrics."""
    scopes = Counter()
    for _, item, variant in cases:
        if _contract_item(item):
            scopes.update(
                (
                    ("OVERALL", None, "ALL"),
                    ("OVERALL_CATEGORY", None, item.category),
                    ("VARIANT", variant.id, "ALL"),
                    ("CATEGORY", variant.id, item.category),
                )
            )
    if bool(scopes) != (frozen_execution_outcome_version(manifest) == VERSION):
        _invalid_metrics()
    pending = {(*scope, name) for scope in scopes for name in METRIC_NAMES}
    for row in records:
        if row.metric_name not in METRIC_NAMES:
            continue
        key = (row.dimension, row.experiment_variant_id, row.category, row.metric_name)
        if (
            key not in pending
            or row.evaluator_version != VERSION
            or row.direction != MetricDirection.HIGHER_IS_BETTER
            or not isinstance(row.details, Mapping)
            or row.details.get("name") != row.metric_name
            or row.details.get("evaluator_version") != VERSION
            or row.details.get("status") != row.status
            or row.details.get("sample_count") != row.sample_count
            or row.details.get("reason") != row.reason
            or (row.status == MetricStatus.AVAILABLE) != (row.value is not None)
            or not _matches_numbers(row)
            or not _matches_coverage(row, scopes[key[:3]])
        ):
            _invalid_metrics()
        pending.remove(key)
    if pending:
        _invalid_metrics()


def verify_execution_comparison(comparison, snapshot, output):
    """Check both projections against the already verified persisted variant rows."""
    enabled = frozen_execution_outcome_version(snapshot.evaluator_manifest) == VERSION
    versions, metrics = comparison.evaluator_versions, comparison.metrics
    if not enabled:
        if any(
            isinstance(fields, Mapping) and any(name in fields for name in METRIC_NAMES)
            for fields in (versions, metrics)
        ):
            _invalid_comparison()
        return
    if (
        comparison.evaluator_manifest_hash != snapshot.evaluator_manifest_hash
        or not isinstance(versions, Mapping)
        or not isinstance(metrics, Mapping)
    ):
        _invalid_comparison()
    for name in METRIC_NAMES:
        pair = metrics.get(name)
        if (
            versions.get(name) != VERSION
            or not isinstance(pair, Mapping)
            or pair.get("direction") != MetricDirection.HIGHER_IS_BETTER
        ):
            _invalid_comparison()
        for side, variant_id in (
            ("baseline", comparison.baseline_variant_id),
            ("candidate", comparison.candidate_variant_id),
        ):
            original = output["variants"].get(str(variant_id), {}).get(name)
            if original is None or pair.get(side) != original:
                _invalid_comparison()


def _invalid_comparison():
    raise AgentHubError(
        "EVALUATION_COMPARISON_INTEGRITY_ERROR",
        "Execution comparison does not match the frozen metric snapshot.",
        409,
    )
