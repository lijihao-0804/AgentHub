"""Verify immutable inputs before a new gate decision, without reactivating history."""

import math
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.models import (
    EvaluationExperiment,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.scoring.case_profile import reduce_case_outcomes
from packages.evaluation.scoring.identity import (
    VerifiedProfileIdentity,
    verify_profile_identity,
    verify_run_manifest,
)
from packages.evaluation.scoring.models import EvaluationProfileVersion
from packages.evaluation.scoring.reducer import ScoreOutcome


async def verify_decision_plan(
    session: AsyncSession, run: EvaluationExperimentRun, comparison: Any
) -> None:
    """Rebuild the frozen plan from rows. Never resolve LATEST or recalibrate on read."""
    from packages.evaluation.experiments import ExperimentService
    from packages.evaluation.reproducibility import experiment_spec_hash

    experiment = await session.scalar(
        select(EvaluationExperiment).where(
            EvaluationExperiment.workspace_id == run.workspace_id,
            EvaluationExperiment.id == run.experiment_id,
        )
    )
    verify_run_manifest(run, experiment)
    variants = list(
        await session.scalars(
            select(EvaluationExperimentVariant)
            .where(
                EvaluationExperimentVariant.workspace_id == run.workspace_id,
                EvaluationExperimentVariant.experiment_id == run.experiment_id,
            )
            .order_by(EvaluationExperimentVariant.ordinal, EvaluationExperimentVariant.id)
        )
    )
    spec = experiment.spec_json
    projection = ExperimentService()._project_definition(
        experiment, variants, spec.get("runtime", {})
    )
    if "runtime" not in spec:
        projection.pop("runtime")
    pair = {comparison.baseline_variant_id, comparison.candidate_variant_id}
    if (
        len(pair) != 2
        or not pair.issubset({variant.id for variant in variants})
        or experiment_spec_hash(projection) != run.experiment_spec_hash
        or experiment.dataset_version_id != run.dataset_version_id
        or experiment.dataset_content_hash != run.dataset_hash
        or experiment.split != run.split
        or experiment.purpose != run.purpose
        or experiment.repetitions != run.repetitions
        or experiment.build_sha != run.git_commit
        or experiment.evidence_level != run.evidence_level
        or experiment.profile_version_id != run.profile_version_id
        or experiment.environment_profile_version_id != run.environment_profile_version_id
        or experiment.execution_policy_version_id != run.execution_policy_version_id
        or experiment.budget_policy != run.budget_policy
    ):
        raise AgentHubError(
            "EVALUATION_EXPERIMENT_INTEGRITY_ERROR",
            "The decision inputs differ from the frozen execution plan.",
            409,
        )


async def scoring_manifest_matches(
    session: AsyncSession, scoring_run: Any, planned_count: int
) -> bool:
    """Match a trial-bearing revision to the independently persisted scorer configuration."""
    snapshot = scoring_run.metrics_snapshot
    if not isinstance(snapshot, Mapping):
        return False
    if (
        snapshot.get("method_version") != scoring_run.method_version
        or snapshot.get("evidence_snapshot_hash") != scoring_run.evidence_snapshot_hash
        or type(snapshot.get("planned_trial_count")) is not int
        or snapshot["planned_trial_count"] != planned_count
        or type(snapshot.get("case_count")) is not int
        or snapshot["case_count"] != planned_count
    ):
        return False
    if scoring_run.profile_version_id is None:
        return (
            snapshot.get("profile_version_id") is None
            and snapshot.get("profile_hash") is None
            and snapshot.get("scoring_version") == "legacy-v1"
            and snapshot.get("scorers") == []
        )
    profile = await session.scalar(
        select(EvaluationProfileVersion).where(
            EvaluationProfileVersion.workspace_id == scoring_run.workspace_id,
            EvaluationProfileVersion.id == scoring_run.profile_version_id,
        )
    )
    if profile is None or profile.profile_hash != scoring_run.profile_hash:
        return False
    identity = verify_profile_identity(profile, require_published=False)
    expected = [
        {
            "scorer_id": scorer.id,
            "type": scorer.type,
            "version": scorer.version,
            "implementation": scorer.implementation,
            "config_hash": scorer.config_hash,
        }
        for scorer in identity.scorers
    ]
    from packages.evaluation.history.service import (
        ScoringRunService,
        _requires_ledger,
        _scoring_input_hash,
    )

    if _requires_ledger(identity):
        rows = await ScoringRunService(session)._case_rows(
            scoring_run.workspace_id, scoring_run.source_experiment_run_id
        )
        if snapshot.get("scoring_input_hash") != _scoring_input_hash(rows):
            return False
    if not all(_trial_matches(trial, identity) for trial in snapshot["trial_snapshot"]["trials"]):
        return False
    return (
        snapshot.get("profile_version_id") == str(profile.id)
        and snapshot.get("profile_hash") == profile.profile_hash
        and snapshot.get("profile_hash_schema_version") == identity.hash_schema_version
        and snapshot.get("scoring_version") == identity.hash_schema_version
        and snapshot.get("evidence_requirements_hash") == identity.evidence_requirements_hash
        and snapshot.get("scorers") == expected
    )


def _trial_matches(trial: Mapping[str, Any], identity: VerifiedProfileIdentity) -> bool:
    """Reject contradictory aggregates even if each scorer's name and hash match."""
    recorded = trial.get("scorers")
    if trial["execution_status"] != "SUCCEEDED":
        return (
            recorded == []
            and trial.get("coverage") == {}
            and trial.get("status") == "NOT_AVAILABLE"
        )
    if not isinstance(recorded, list) or len(recorded) != len(identity.scorers):
        return False
    config = identity.config
    weights = config.get("quality_weights") or {}
    outcomes = {}
    for scorer, spec, entry in zip(identity.scorers, config["scorers"], recorded, strict=True):
        if not isinstance(entry, Mapping):
            return False
        weight = float(spec.get("weight") or 0)
        if scorer.role == "QUALITY" and not weight:
            weight = float(weights.get(scorer.id, 0))
        value = entry.get("value")
        status = entry.get("status")
        if (
            entry.get("scorer_id") != scorer.id
            or entry.get("type") != scorer.type
            or entry.get("role") != scorer.role
            or entry.get("version") != scorer.version
            or entry.get("implementation") != scorer.implementation
            or entry.get("scorer_config_hash") != scorer.config_hash
            or type(entry.get("weight")) not in (float, int)
            or entry["weight"] != weight
            or isinstance(entry.get("min_score"), bool)
            or entry.get("min_score") != spec.get("min_score")
            or status not in ("PASS", "FAIL", "UNKNOWN", "NOT_AVAILABLE")
            or (value is not None and (type(value) not in (float, int) or not 0 <= value <= 1))
        ):
            return False
        outcomes[scorer.id] = ScoreOutcome(
            value,
            status,
            scorer.role,
            weight,
            spec.get("min_score"),
            scorer_type=scorer.type,
            scorer_version=scorer.version,
        )
    result = reduce_case_outcomes(outcomes, config)
    coverage = trial.get("coverage")
    quality = trial.get("quality_score")
    return (
        isinstance(coverage, Mapping)
        and all(type(n) is int for n in coverage.values())
        and coverage == result.coverage
        and trial.get("status") == result.status
        and trial.get("task_success") == result.task_success
        and trial.get("safety_verdict") == result.safety_verdict
        and (
            quality is result.quality_score is None
            or (
                quality is not None
                and result.quality_score is not None
                and math.isclose(quality, result.quality_score, rel_tol=1e-12)
            )
        )
    )
