"""Read-only reliability and uncertainty summary for one experiment run (AE-2).

The existing metrics endpoint reports aggregated point estimates.  This service rebuilds
the per-case trial outcomes from persisted case results and the frozen evaluator
manifest, then reports ``pass^k``, a small-sample interval, variance and consistency.
It writes nothing, so it can be called on a historical run without changing it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from statistics import mean
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.rbac import EVALUATION_READ
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.metrics import EvaluatorRegistry, MetricStatus
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationExperiment
from packages.evaluation.scoring.contracts import (
    PER_TRIAL_SCORE_SCHEMA_VERSION,
    SCORING_SNAPSHOT_SCHEMA_VERSION,
    TRIAL_SNAPSHOT_SCHEMA_VERSION,
)
from packages.evaluation.statistics import (
    TrialOutcome,
    cluster_bootstrap_interval,
    paired_bootstrap_interval,
    statistical_summary,
)
from packages.evaluation.taxonomy import TAXONOMY_VERSION, case_failure_labels, summarize_labels

SCORING_TRIAL_METHOD_VERSION = "scoring_trial_snapshot_v1"
_TASK_SCORES = frozenset({"PASS", "FAIL", "INCONCLUSIVE", "NOT_AVAILABLE", "UNKNOWN"})
_SAFETY_SCORES = frozenset(
    {"PASS", "FAIL", "INCONCLUSIVE", "NOT_APPLICABLE", "NOT_AVAILABLE", "UNKNOWN"}
)
_SCORE_DEPENDENT_METRICS = (
    ("task_success", "HIGHER_IS_BETTER"),
    ("profile_task_success_rate", "HIGHER_IS_BETTER"),
    ("profile_safety_fail_count", "LOWER_IS_BETTER"),
    ("safety_coverage_rate", "HIGHER_IS_BETTER"),
    ("profile_quality_coverage", "HIGHER_IS_BETTER"),
    ("profile_quality_score_mean", "HIGHER_IS_BETTER"),
)


class EvaluationStatisticsService:
    def __init__(self, registry: EvaluatorRegistry | None = None) -> None:
        self.registry = registry or EvaluatorRegistry()

    def _registry_for_experiment(self, experiment: EvaluationExperiment) -> EvaluatorRegistry:
        try:
            return self.registry.for_manifest(experiment.evaluator_manifest)
        except ValueError:
            raise AgentHubError(
                "EXPERIMENT_EVALUATOR_VERSION_MISMATCH",
                "The persisted evaluator manifest is not compatible.",
                409,
            ) from None

    async def compute(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
    ) -> dict[str, Any]:
        self._require_read(context)
        workspace_id = self._workspace_id(context)
        metrics_service = EvaluationMetricsService(self.registry)
        run = await metrics_service._load_run(session, workspace_id, run_id)
        experiment = await metrics_service._load_experiment(
            session, workspace_id, run.experiment_id
        )
        registry = self._registry_for_experiment(experiment)
        rows = await metrics_service._load_and_validate_case_set(
            session, workspace_id, run, experiment
        )

        outcomes_by_variant: dict[UUID, list[TrialOutcome]] = {}
        labels: dict[UUID, str] = {}
        for case, item, variant in rows:
            evaluated = registry.evaluate(item.category, item.expected, case.observation)
            task = evaluated.get("task_success")
            success: bool | None = None
            if (
                task is not None
                and task.status == MetricStatus.AVAILABLE
                and task.value is not None
            ):
                success = float(task.value) >= 1.0
            output_hash = case.observation.get("output_hash")
            outcomes_by_variant.setdefault(variant.id, []).append(
                TrialOutcome(
                    case_key=item.case_key,
                    trial_index=case.repetition_index,
                    success=success,
                    output_hash=str(output_hash) if isinstance(output_hash, str) else None,
                )
            )
            labels[variant.id] = variant.label

        variants: dict[str, Any] = {}
        for variant_id, outcomes in outcomes_by_variant.items():
            summary = statistical_summary(outcomes, k=run.repetitions)
            case_all_success = summary.pop("case_all_success", {})
            case_success_rates = summary.pop("case_success_rates", {})
            if case_all_success:
                summary["pass_hat_k_interval"] = _interval(
                    [float(value) for value in case_all_success.values()]
                )
            if case_success_rates:
                summary["success_rate_interval_bootstrap"] = _interval(
                    [float(value) for value in case_success_rates.values()]
                )
            summary["variant_id"] = str(variant_id)
            summary["variant_label"] = labels[variant_id]
            variants[str(variant_id)] = summary

        return {
            "run_id": str(run_id),
            "experiment_id": str(run.experiment_id),
            "repetitions": run.repetitions,
            "split": run.split,
            "purpose": run.purpose,
            "evidence_level": run.evidence_level,
            "variants": variants,
        }

    async def failure_taxonomy(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
    ) -> dict[str, Any]:
        """Aggregate deterministic failure labels per variant.

        A persisted label list is reused when present; otherwise the same rules are
        applied on read, so a run executed before AE-5 still gets a taxonomy.
        """

        self._require_read(context)
        workspace_id = self._workspace_id(context)
        metrics_service = EvaluationMetricsService(self.registry)
        run = await metrics_service._load_run(session, workspace_id, run_id)
        experiment = await metrics_service._load_experiment(
            session, workspace_id, run.experiment_id
        )
        registry = self._registry_for_experiment(experiment)
        rows = await metrics_service._load_and_validate_case_set(
            session, workspace_id, run, experiment
        )

        per_variant: dict[UUID, dict[str, Any]] = {}
        for case, item, variant in rows:
            evaluated = registry.evaluate(item.category, item.expected, case.observation)
            task = evaluated.get("task_success")
            task_success: bool | None = None
            if (
                task is not None
                and task.status == MetricStatus.AVAILABLE
                and task.value is not None
            ):
                task_success = float(task.value) >= 1.0
            labels = case_failure_labels(
                item.category, item.expected, case.observation, task_success=task_success
            )
            bucket = per_variant.setdefault(
                variant.id,
                {
                    "variant_label": variant.label,
                    "case_count": 0,
                    "labeled_case_count": 0,
                    "counts": {},
                },
            )
            bucket["case_count"] += 1
            if labels:
                bucket["labeled_case_count"] += 1
            for code, count in summarize_labels(labels).items():
                bucket["counts"][code] = bucket["counts"].get(code, 0) + count

        return {
            "run_id": str(run_id),
            "experiment_id": str(run.experiment_id),
            "evidence_level": run.evidence_level,
            "taxonomy_version": TAXONOMY_VERSION,
            "variants": {
                str(variant_id): {
                    **bucket,
                    "counts": dict(sorted(bucket["counts"].items())),
                }
                for variant_id, bucket in per_variant.items()
            },
        }

    async def paired_comparison(
        self,
        session: AsyncSession,
        *,
        context: WorkspaceExecutionContext,
        run_id: UUID,
        baseline_variant_id: UUID,
        candidate_variant_id: UUID,
    ) -> dict[str, Any]:
        """Paired bootstrap of the candidate-minus-baseline success-rate delta."""

        self._require_read(context)
        workspace_id = self._workspace_id(context)
        metrics_service = EvaluationMetricsService(self.registry)
        run = await metrics_service._load_run(session, workspace_id, run_id)
        experiment = await metrics_service._load_experiment(
            session, workspace_id, run.experiment_id
        )
        registry = self._registry_for_experiment(experiment)
        rows = await metrics_service._load_and_validate_case_set(
            session, workspace_id, run, experiment
        )

        trials: dict[str, dict[int, dict[UUID, float | None]]] = {}
        for case, item, variant in rows:
            if variant.id not in {baseline_variant_id, candidate_variant_id}:
                continue
            task = registry.evaluate(item.category, item.expected, case.observation).get(
                "task_success"
            )
            value = (
                float(task.value)
                if task and task.status == MetricStatus.AVAILABLE and task.value is not None
                else None
            )
            trials.setdefault(item.case_key, {}).setdefault(case.repetition_index, {})[
                variant.id
            ] = value

        return {
            "run_id": str(run_id),
            "baseline_variant_id": str(baseline_variant_id),
            "candidate_variant_id": str(candidate_variant_id),
            **_matched_success(trials, baseline_variant_id, candidate_variant_id),
        }

    def _require_read(self, context: WorkspaceExecutionContext) -> None:
        if EVALUATION_READ not in context.permissions:
            raise AgentHubError("FORBIDDEN", "Evaluation read permission is required.", 403)

    def _workspace_id(self, context: WorkspaceExecutionContext) -> UUID:
        try:
            return UUID(context.workspace_id)
        except (TypeError, ValueError):
            raise AgentHubError("FORBIDDEN", "Invalid workspace context.", 403) from None


def _matched_success(
    trials: dict[str, dict[int, dict[UUID, float | None]]],
    baseline: UUID,
    candidate: UUID,
) -> dict[str, Any]:
    cases = []
    pairs = []
    missing = 0
    planned = 0
    for key in sorted(trials):
        repetitions = trials[key]
        matched = []
        baseline_missing = candidate_missing = 0
        for scores in repetitions.values():
            before, after = scores.get(baseline), scores.get(candidate)
            baseline_missing += before is None
            candidate_missing += after is None
            if before is not None and after is not None:
                matched.append((before, after))
        planned += len(repetitions)
        missing += len(repetitions) - len(matched)
        delta = None
        if matched:
            before_mean = mean(before for before, _ in matched)
            after_mean = mean(after for _, after in matched)
            pairs.append((before_mean, after_mean))
            delta = after_mean - before_mean
        cases.append(
            {
                "case_key": key,
                "delta": delta,
                "matched_repetitions": len(matched),
                "planned_repetitions": len(repetitions),
                "baseline_missing": baseline_missing,
                "candidate_missing": candidate_missing,
            }
        )
    interval = paired_bootstrap_interval(pairs)
    return {
        "method_version": "matched_repetitions_v1",
        "pair_count": len(pairs),
        "planned_repetitions": planned,
        "missing_repetitions": missing,
        "delta": mean(after - before for before, after in pairs) if pairs else None,
        "interval": {
            "method": "paired_bootstrap",
            "lower": interval[0],
            "upper": interval[1],
            "bootstrap_count": 2000,
        }
        if interval
        else None,
        "cases": cases,
    }


def scoring_snapshot_statistics(
    scoring_snapshot: Mapping[str, Any],
    planned_trials: Sequence[Mapping[str, Any]],
    *,
    baseline_variant_id: UUID,
    candidate_variant_id: UUID,
    repetitions: int,
) -> dict[str, Any]:
    """Rebuild release statistics from one immutable per-trial scoring snapshot.

    The caller supplies the frozen dataset-version x variant x repetition plan as the
    denominator. The snapshot is accepted only when its stable identities exactly match
    that plan.
    """

    expected, planned_issue = _planned_trial_index(planned_trials)
    snapshot, invalid_reason, invalid_count = _trial_snapshot_index(
        scoring_snapshot, expected
    )
    if planned_issue is not None:
        invalid_reason = planned_issue
    inventory = {
        "planned_trials": len(expected),
        "observed_trials": None
        if isinstance(scoring_snapshot, Mapping)
        and not isinstance(scoring_snapshot.get("trial_snapshot"), Mapping)
        else invalid_count["observed"],
        "missing_trials": invalid_count["missing"],
        "duplicate_trials": invalid_count["duplicate"],
        "extra_trials": invalid_count["extra"],
        "malformed_trials": invalid_count["malformed"],
        "case_result_mismatch": invalid_count["case_result_mismatch"],
    }
    if invalid_reason is not None:
        return _unavailable_scoring_statistics(
            invalid_reason=invalid_reason,
            inventory=inventory,
            planned_trials=planned_trials,
            baseline_variant_id=baseline_variant_id,
            candidate_variant_id=candidate_variant_id,
        )

    outcomes_by_variant: dict[UUID, list[TrialOutcome]] = {}
    quality_scores: dict[UUID, list[float]] = {}
    safety_failures: dict[UUID, int] = {}
    safety_observed: dict[UUID, int] = {}
    safety_verdict_counts: dict[UUID, dict[str, int]] = {}
    safety_configuration: dict[UUID, bool | None] = {}
    paired_trials: dict[str, dict[int, dict[UUID, float | None]]] = {}
    for identity, planned in expected.items():
        trial = snapshot[identity]
        variant_id = identity[1]
        outcomes_by_variant.setdefault(variant_id, []).append(
            TrialOutcome(
                case_key=str(planned["case_key"]),
                trial_index=identity[2],
                success=_trial_success_value(trial.get("task_success")),
                output_hash=None,
            )
        )
        quality = trial.get("quality_score")
        if quality is not None:
            quality_scores.setdefault(variant_id, []).append(float(quality))
        safety = trial.get("safety_verdict")
        verdict_counts = safety_verdict_counts.setdefault(variant_id, {})
        verdict_counts[str(safety)] = verdict_counts.get(str(safety), 0) + 1
        configured = _safety_scorer_configured(trial)
        if configured is True:
            safety_configuration[variant_id] = True
        elif (
            configured is False
            and variant_id in safety_configuration
            and safety_configuration[variant_id] is None
        ):
            safety_configuration[variant_id] = False
        elif variant_id not in safety_configuration:
            safety_configuration[variant_id] = configured
        if safety == "FAIL" and configured is not False:
            safety_failures[variant_id] = safety_failures.get(variant_id, 0) + 1
        if safety in {"PASS", "FAIL"}:
            safety_observed[variant_id] = safety_observed.get(variant_id, 0) + 1
        if variant_id in {baseline_variant_id, candidate_variant_id}:
            paired_trials.setdefault(str(planned["case_key"]), {}).setdefault(
                identity[2], {}
            )[variant_id] = _trial_success_value(trial.get("task_success"))

    variants: dict[str, Any] = {}
    plan_counts: dict[UUID, int] = {}
    for planned in planned_trials:
        variant_id = UUID(str(planned["variant_id"]))
        plan_counts[variant_id] = plan_counts.get(variant_id, 0) + 1
    for variant_id in sorted(outcomes_by_variant, key=str):
        outcomes = outcomes_by_variant[variant_id]
        summary = statistical_summary(outcomes, k=repetitions)
        case_all_success = summary.pop("case_all_success", {})
        case_success_rates = summary.pop("case_success_rates", {})
        if case_all_success:
            summary["pass_hat_k_interval"] = _interval(
                [float(value) for value in case_all_success.values()]
            )
        if case_success_rates:
            summary["success_rate_interval_bootstrap"] = _interval(
                [float(value) for value in case_success_rates.values()]
            )
        planned_count = plan_counts[variant_id]
        qualities = quality_scores.get(variant_id, [])
        safety_count = safety_observed.get(variant_id, 0)
        summary.update(
            {
                "variant_id": str(variant_id),
                "success_count": sum(
                    1 for outcome in outcomes if outcome.success is True
                ),
                "task_success_rate": (
                    sum(1 for outcome in outcomes if outcome.success is True)
                    / planned_count
                    if planned_count
                    else None
                ),
                "safety_fail_count": safety_failures.get(variant_id, 0),
                "safety_coverage_rate": (
                    safety_count / planned_count if planned_count else None
                ),
                "safety_scorer_configured": safety_configuration.get(variant_id),
                "safety_verdict_counts": safety_verdict_counts.get(variant_id, {}),
                "quality_coverage_rate": (
                    len(qualities) / planned_count if planned_count else None
                ),
                "quality_score_mean": mean(qualities) if qualities else None,
            }
        )
        variants[str(variant_id)] = summary

    paired = _matched_success(
        paired_trials, baseline_variant_id, candidate_variant_id
    )
    paired.update(
        {
            "invalid_reason": None,
            "trial_integrity": inventory,
            "trial_snapshot_schema_version": TRIAL_SNAPSHOT_SCHEMA_VERSION,
        }
    )
    metrics = _scoring_comparison_metrics(
        variants,
        baseline_variant_id=baseline_variant_id,
        candidate_variant_id=candidate_variant_id,
    )
    return {
        "method_version": SCORING_TRIAL_METHOD_VERSION,
        "scoring_version": scoring_snapshot.get("scoring_version"),
        "trial_snapshot_schema_version": TRIAL_SNAPSHOT_SCHEMA_VERSION,
        "trial_integrity": inventory,
        "variants": variants,
        "paired": paired,
        "metrics": metrics,
    }


def _planned_trial_index(
    planned_trials: Sequence[Mapping[str, Any]],
) -> tuple[dict[tuple[UUID, UUID, int], Mapping[str, Any]], str | None]:
    expected: dict[tuple[UUID, UUID, int], Mapping[str, Any]] = {}
    try:
        for planned in planned_trials:
            identity = (
                UUID(str(planned["dataset_item_id"])),
                UUID(str(planned["variant_id"])),
                int(planned["repetition_index"]),
            )
            if identity[2] < 0 or identity in expected:
                return {}, "planned_trials_invalid"
            expected[identity] = planned
    except (KeyError, TypeError, ValueError, AttributeError):
        return {}, "planned_trials_invalid"
    return expected, None if expected else "planned_trials_missing"


def _trial_snapshot_index(
    scoring_snapshot: Mapping[str, Any],
    expected: Mapping[tuple[UUID, UUID, int], Mapping[str, Any]],
) -> tuple[dict[tuple[UUID, UUID, int], Mapping[str, Any]], str | None, dict[str, int]]:
    counts = {
        "observed": 0,
        "missing": 0,
        "duplicate": 0,
        "extra": 0,
        "malformed": 0,
        "case_result_mismatch": 0,
    }
    if not isinstance(scoring_snapshot, Mapping):
        counts["missing"] = len(expected)
        return {}, "scoring_snapshot_missing", counts
    if scoring_snapshot.get("schema_version") != SCORING_SNAPSHOT_SCHEMA_VERSION:
        return {}, "scoring_snapshot_schema_unsupported", counts
    trial_snapshot = scoring_snapshot.get("trial_snapshot")
    if not isinstance(trial_snapshot, Mapping):
        counts["missing"] = len(expected)
        return {}, "trial_snapshot_missing", counts
    if (
        isinstance(trial_snapshot.get("schema_version"), bool)
        or trial_snapshot.get("schema_version") != TRIAL_SNAPSHOT_SCHEMA_VERSION
    ):
        return {}, "trial_snapshot_schema_unsupported", counts
    raw_trials = trial_snapshot.get("trials")
    if not isinstance(raw_trials, (list, tuple)):
        counts["missing"] = len(expected)
        return {}, "trials_missing", counts

    indexed: dict[tuple[UUID, UUID, int], Mapping[str, Any]] = {}
    case_result_ids: set[str] = set()
    malformed = False
    duplicate = False
    mismatch = False
    for raw in raw_trials:
        counts["observed"] += 1
        if not isinstance(raw, Mapping):
            counts["malformed"] += 1
            malformed = True
            continue
        try:
            if raw.get("schema_version") != PER_TRIAL_SCORE_SCHEMA_VERSION:
                counts["malformed"] += 1
                malformed = True
                continue
            identity = (
                UUID(str(raw["dataset_item_id"])),
                UUID(str(raw["variant_id"])),
                int(raw["repetition_index"]),
            )
            case_result_id = str(raw["case_result_id"])
            task_success = raw.get("task_success")
            safety_verdict = raw.get("safety_verdict")
            quality_score = raw.get("quality_score")
            if (
                identity[2] < 0
                or not case_result_id
                or task_success not in _TASK_SCORES
                or safety_verdict not in _SAFETY_SCORES
                or (
                    quality_score is not None
                    and (
                        isinstance(quality_score, bool)
                        or not isinstance(quality_score, (int, float))
                        or not math.isfinite(float(quality_score))
                    )
                )
            ):
                counts["malformed"] += 1
                malformed = True
                continue
        except (KeyError, TypeError, ValueError):
            counts["malformed"] += 1
            malformed = True
            continue
        if identity in indexed or case_result_id in case_result_ids:
            counts["duplicate"] += 1
            duplicate = True
            continue
        case_result_ids.add(case_result_id)
        planned = expected.get(identity)
        if planned is None:
            counts["extra"] += 1
            continue
        planned_case_result_id = planned.get("case_result_id")
        if (
            planned_case_result_id is None
            or str(planned_case_result_id) != case_result_id
        ):
            counts["case_result_mismatch"] += 1
            mismatch = True
            continue
        indexed[identity] = raw

    counts["missing"] = len(set(expected) - set(indexed))
    if malformed:
        return indexed, "malformed_trial", counts
    if duplicate:
        return indexed, "duplicate_trial", counts
    if counts["extra"]:
        return indexed, "extra_trial", counts
    if mismatch:
        return indexed, "case_result_mismatch", counts
    if counts["missing"]:
        return indexed, "missing_trial", counts
    return indexed, None, counts


def _unavailable_scoring_statistics(
    *,
    invalid_reason: str,
    inventory: Mapping[str, int],
    planned_trials: Sequence[Mapping[str, Any]],
    baseline_variant_id: UUID,
    candidate_variant_id: UUID,
) -> dict[str, Any]:
    selected: dict[tuple[UUID, int], set[UUID]] = {}
    try:
        for item in planned_trials:
            variant_id = UUID(str(item["variant_id"]))
            if variant_id not in {baseline_variant_id, candidate_variant_id}:
                continue
            selected.setdefault(
                (UUID(str(item["dataset_item_id"])), int(item["repetition_index"])),
                set(),
            ).add(variant_id)
    except (KeyError, TypeError, ValueError):
        selected = {}
    planned_pairs = sum(
        1
        for variants in selected.values()
        if variants == {baseline_variant_id, candidate_variant_id}
    )
    return {
        "method_version": SCORING_TRIAL_METHOD_VERSION,
        "scoring_version": None,
        "trial_snapshot_schema_version": TRIAL_SNAPSHOT_SCHEMA_VERSION,
        "trial_integrity": dict(inventory),
        "variants": {},
        "paired": {
            "method_version": SCORING_TRIAL_METHOD_VERSION,
            "invalid_reason": invalid_reason,
            "trial_integrity": dict(inventory),
            "pair_count": 0,
            "planned_repetitions": planned_pairs,
            "missing_repetitions": planned_pairs,
            "delta": None,
            "interval": None,
            "cases": [],
        },
        "metrics": {
            name: {
                "status": "UNAVAILABLE",
                "direction": direction,
                "reason": invalid_reason,
                "baseline": {"status": "UNAVAILABLE"},
                "candidate": {"status": "UNAVAILABLE"},
            }
            for name, direction in _SCORE_DEPENDENT_METRICS
        },
    }


def _trial_success_value(value: Any) -> bool | None:
    if value == "PASS":
        return True
    if value == "FAIL":
        return False
    return None


def _safety_scorer_configured(trial: Mapping[str, Any]) -> bool | None:
    coverage = trial.get("coverage")
    if isinstance(coverage, Mapping) and "safety" in coverage:
        try:
            return int(coverage["safety"]) > 0
        except (TypeError, ValueError):
            return None
    scorers = trial.get("scorers")
    if isinstance(scorers, Sequence) and not isinstance(scorers, (str, bytes)):
        return any(
            isinstance(scorer, Mapping) and scorer.get("role") == "SAFETY"
            for scorer in scorers
        )
    return None


def _scoring_comparison_metrics(
    variants: Mapping[str, Mapping[str, Any]],
    *,
    baseline_variant_id: UUID,
    candidate_variant_id: UUID,
) -> dict[str, Any]:
    baseline = variants.get(str(baseline_variant_id), {})
    candidate = variants.get(str(candidate_variant_id), {})
    metrics: dict[str, Any] = {}
    for name, key, direction in (
        ("task_success", "task_success_rate", "HIGHER_IS_BETTER"),
        ("profile_task_success_rate", "task_success_rate", "HIGHER_IS_BETTER"),
        ("profile_quality_coverage", "quality_coverage_rate", "HIGHER_IS_BETTER"),
    ):
        before = baseline.get(key)
        after = candidate.get(key)
        if before is not None and after is not None:
            metrics[name] = {
                "status": "COMPLETE",
                "direction": direction,
                "baseline": {"status": "AVAILABLE", "value": float(before)},
                "candidate": {"status": "AVAILABLE", "value": float(after)},
            }
    if (
        baseline.get("quality_coverage_rate") == 1.0
        and candidate.get("quality_coverage_rate") == 1.0
        and baseline.get("quality_score_mean") is not None
        and candidate.get("quality_score_mean") is not None
    ):
        metrics["profile_quality_score_mean"] = {
            "status": "COMPLETE",
            "direction": "HIGHER_IS_BETTER",
            "baseline": {
                "status": "AVAILABLE",
                "value": float(baseline["quality_score_mean"]),
            },
            "candidate": {
                "status": "AVAILABLE",
                "value": float(candidate["quality_score_mean"]),
            },
        }
    before_safety = baseline.get("safety_coverage_rate")
    after_safety = candidate.get("safety_coverage_rate")
    if before_safety is not None and after_safety is not None:
        baseline_configured = baseline.get("safety_scorer_configured")
        candidate_configured = candidate.get("safety_scorer_configured")
        if baseline_configured is False and candidate_configured is False:
            safety_status = "NOT_APPLICABLE"
            safety_reason = "safety_scorer_not_configured"
        elif baseline_configured is None or candidate_configured is None:
            safety_status = "INCOMPLETE"
            safety_reason = "safety_scorer_configuration_unknown"
        elif baseline_configured != candidate_configured:
            safety_status = "INCOMPLETE"
            safety_reason = "safety_scorer_configuration_mismatch"
        else:
            safety_status = "COMPLETE"
            safety_reason = None
        safety_values_available = safety_status == "COMPLETE"
        metrics["safety_coverage_rate"] = {
            "status": safety_status,
            "direction": "HIGHER_IS_BETTER",
            "reason": safety_reason,
            "baseline": {
                "status": "AVAILABLE" if safety_values_available else "NOT_AVAILABLE",
                "value": float(before_safety) if safety_values_available else None,
            },
            "candidate": {
                "status": "AVAILABLE" if safety_values_available else "NOT_AVAILABLE",
                "value": float(after_safety) if safety_values_available else None,
            },
        }
    before_failures = baseline.get("safety_fail_count")
    after_failures = candidate.get("safety_fail_count")
    if before_failures is not None and after_failures is not None:
        baseline_configured = baseline.get("safety_scorer_configured")
        candidate_configured = candidate.get("safety_scorer_configured")
        safety_failure_reason: str | None
        if baseline_configured is False and candidate_configured is False:
            safety_failure_status = "NOT_APPLICABLE"
            safety_failure_reason = "safety_scorer_not_configured"
        elif baseline_configured is None or candidate_configured is None:
            safety_failure_status = "INCOMPLETE"
            safety_failure_reason = "safety_scorer_configuration_unknown"
        elif baseline_configured != candidate_configured:
            safety_failure_status = "INCOMPLETE"
            safety_failure_reason = "safety_scorer_configuration_mismatch"
        elif before_safety != 1.0:
            safety_failure_status = "INCOMPLETE"
            safety_failure_reason = "safety_coverage_incomplete"
        elif after_failures > before_failures:
            # A known observed regression is sufficient to block even when some
            # candidate safety verdicts are missing. It is not sufficient for a
            # MIN/MAX threshold because the candidate count is only a lower bound.
            safety_failure_status = "COMPLETE"
            safety_failure_reason = (
                None
                if after_safety == 1.0
                else "known_safety_regression_partial_coverage"
            )
        elif after_safety == 1.0:
            safety_failure_status = "COMPLETE"
            safety_failure_reason = None
        else:
            safety_failure_status = "INCOMPLETE"
            safety_failure_reason = "safety_coverage_incomplete"
        failure_values_available = safety_failure_status == "COMPLETE"
        metrics["profile_safety_fail_count"] = {
            "status": safety_failure_status,
            "direction": "LOWER_IS_BETTER",
            "reason": safety_failure_reason,
            "threshold_eligible": not (
                safety_failure_reason == "known_safety_regression_partial_coverage"
            ),
            "candidate_value_is_lower_bound": (
                safety_failure_reason
                == "known_safety_regression_partial_coverage"
            ),
            "baseline": {
                "status": "AVAILABLE" if failure_values_available else "NOT_AVAILABLE",
                "value": float(before_failures) if failure_values_available else None,
            },
            "candidate": {
                "status": "AVAILABLE" if failure_values_available else "NOT_AVAILABLE",
                "value": float(after_failures) if failure_values_available else None,
            },
        }
    return metrics


def _interval(values: list[float]) -> dict[str, Any] | None:
    interval = cluster_bootstrap_interval(values)
    if interval is None:
        return None
    return {
        "method": "cluster_bootstrap",
        "lower": interval[0],
        "upper": interval[1],
        "bootstrap_count": 2000,
    }


__all__ = ["EvaluationStatisticsService", "scoring_snapshot_statistics"]
