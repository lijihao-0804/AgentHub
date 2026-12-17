"""Persist and execute an E3 evaluation through AgentHub's formal lifecycle."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select

from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    EvaluationHoldoutAnswerGrant,
)
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.service import EvaluationDatasetService


@dataclass(frozen=True)
class E3PlatformLifecycleResult:
    dataset: Any
    dataset_version: Any
    experiment: Any
    run: Any
    holdout_exposure_index: int | None


async def create_and_run_e3_experiment(
    session,
    *,
    context,
    cases: Sequence[Mapping[str, Any]],
    dataset_name: str,
    split: str,
    purpose: str,
    variants: Sequence[Mapping[str, Any]],
    runner: ExperimentRunner,
    experiment_service: ExperimentService | None = None,
    dataset_service: EvaluationDatasetService | None = None,
    experiment_name: str = "E3 support optimization",
    description: str | None = None,
    repetitions: int = 1,
    execution_policy_version_id: UUID | None = None,
    profile_version_id: UUID | None = None,
    environment_profile_version_id: UUID | None = None,
    budget_policy: dict[str, Any] | None = None,
    evidence_level: str = "DETERMINISTIC_CONFORMANCE",
    owner: str = "e3-platform-lifecycle",
    settings=None,
    after_publish: Callable[..., Awaitable[None]] | None = None,
    before_run: Callable[..., Awaitable[None]] | None = None,
) -> E3PlatformLifecycleResult:
    """Create an immutable formal dataset/experiment, queue its run, then execute it.

    Cases must already be supplied by the caller as EvaluationDatasetService item mappings.
    This function never fetches case material or makes provider calls itself. For HOLDOUT,
    the formal ``create_run`` service atomically writes the platform exposure event before
    the runner is invoked.
    """
    if not cases:
        raise ValueError("cases must not be empty")
    split_mapping = {"DEV": "DEV", "VAL": "DEV", "HOLDOUT": "HOLDOUT"}
    if split not in split_mapping:
        raise ValueError("split must be DEV, VAL, or HOLDOUT")
    platform_split = split_mapping[split]
    normalized_cases = [
        {**case, "split": platform_split} if case.get("split") == split else dict(case)
        for case in cases
    ]
    if any(case.get("split") != platform_split for case in normalized_cases):
        raise ValueError("every supplied case must belong to the selected source split")

    datasets = dataset_service or EvaluationDatasetService()
    experiments = experiment_service or ExperimentService()
    dataset = await datasets.create_dataset(
        session,
        context=context,
        name=dataset_name,
    )
    draft = await datasets.create_version(
        session,
        context=context,
        dataset_id=dataset.id,
        items=normalized_cases,
    )
    published = await datasets.publish_version(
        session,
        context=context,
        dataset_id=dataset.id,
        version_id=draft.id,
    )
    if after_publish is not None:
        await after_publish(session, dataset, published)
    experiment = await experiments.create_experiment(
        session,
        context=context,
        name=experiment_name,
        description=description,
        dataset_version_id=published.id,
        split=platform_split,
        purpose=purpose,
        repetitions=repetitions,
        evidence_level=evidence_level,
        execution_policy_version_id=execution_policy_version_id,
        profile_version_id=profile_version_id,
        environment_profile_version_id=environment_profile_version_id,
        budget_policy=budget_policy,
    )
    for variant in variants:
        await experiments.add_variant(
            session,
            context=context,
            experiment_id=experiment.id,
            label=variant["label"],
            agent_version_id=variant["agent_version_id"],
            pricing_snapshot_id=variant["pricing_snapshot_id"],
            ordinal=variant["ordinal"],
            variant_metadata=variant.get("variant_metadata"),
        )
    experiment = await experiments.finalize_experiment(
        session,
        context=context,
        experiment_id=experiment.id,
    )
    run, exposure_index = await experiments.create_run(
        session,
        context=context,
        experiment_id=experiment.id,
    )
    if before_run is not None:
        await before_run(session, run)
    await runner.execute(
        run_id=run.id,
        owner=owner,
        settings=settings,
    )
    return E3PlatformLifecycleResult(
        dataset=dataset,
        dataset_version=published,
        experiment=experiment,
        run=run,
        holdout_exposure_index=exposure_index,
    )


async def audit_source_exposures(
    current_session,
    original_session,
    *,
    workspace_id: UUID,
    original_workspace_id: UUID,
    source_keys: Sequence[str],
    case_keys: Sequence[str] = (),
    source_aliases: Sequence[str] = ("source_id", "source_key", "original_source_id"),
) -> dict[str, Any]:
    """Audit exposure and prior execution by case/source identity in two databases.

    Dataset split is deliberately not used to filter history: old imports sometimes
    mislabeled HOLDOUT rows as DEV. Only identity/provenance, event IDs, statuses and
    counts are read; input, expected answer and result payloads are never selected.
    ``verified_zero`` is true only when both database scans completed and found no
    exposure, run, result or answer-grant evidence.
    """
    identities = tuple(
        dict.fromkeys([*(x for x in source_keys if x), *(x for x in case_keys if x)])
    )
    if not identities:
        return {"current": {}, "original": {}, "verified_zero": False}

    async def audit(session, wid: UUID) -> dict[str, Any]:
        provenance_terms = [
            EvaluationDatasetItem.source_provenance[field].as_string().in_(identities)
            for field in source_aliases
        ]
        item_stmt = select(
            EvaluationDatasetItem.id,
            EvaluationDatasetItem.dataset_version_id,
            EvaluationDatasetItem.case_key,
            EvaluationDatasetItem.source_provenance,
        ).where(
            EvaluationDatasetItem.workspace_id == wid,
            (EvaluationDatasetItem.case_key.in_(identities) | or_(*provenance_terms)),
        )
        item_rows = (await session.execute(item_stmt)).all()
        item_ids = {row[0] for row in item_rows}
        version_ids = {row[1] for row in item_rows}
        matched_cases = {row[2] for row in item_rows}
        for row in item_rows:
            provenance = row[3] or {}
            matched_cases.update(
                value
                for field, value in provenance.items()
                if field in source_aliases and isinstance(value, str) and value in identities
            )

        if not version_ids:
            return {
                "matched_case_keys": sorted(matched_cases),
                "versions": 0,
                "exposure_events": 0,
                "exposures_by_version": {},
                "prior_runs": 0,
                "runs_by_version": {},
                "case_results": 0,
                "case_results_by_version": {},
                "answer_grants": 0,
            }

        exposure_rows = (
            await session.execute(
                select(
                    EvaluationExperimentHoldoutExposure.dataset_version_id,
                    EvaluationExperimentHoldoutExposure.id,
                ).where(
                    EvaluationExperimentHoldoutExposure.workspace_id == wid,
                    EvaluationExperimentHoldoutExposure.dataset_version_id.in_(version_ids),
                )
            )
        ).all()
        run_rows = (
            await session.execute(
                select(
                    EvaluationExperimentRun.dataset_version_id, EvaluationExperimentRun.id
                ).where(
                    EvaluationExperimentRun.workspace_id == wid,
                    EvaluationExperimentRun.dataset_version_id.in_(version_ids),
                )
            )
        ).all()
        result_rows = (
            (
                await session.execute(
                    select(
                        EvaluationDatasetItem.dataset_version_id, EvaluationExperimentCaseResult.id
                    )
                    .join(
                        EvaluationExperimentCaseResult,
                        EvaluationExperimentCaseResult.dataset_item_id == EvaluationDatasetItem.id,
                    )
                    .where(
                        EvaluationExperimentCaseResult.workspace_id == wid,
                        EvaluationExperimentCaseResult.dataset_item_id.in_(item_ids),
                    )
                )
            ).all()
            if item_ids
            else []
        )
        dataset_ids = (
            (
                await session.execute(
                    select(EvaluationDatasetVersion.dataset_id).where(
                        EvaluationDatasetVersion.workspace_id == wid,
                        EvaluationDatasetVersion.id.in_(version_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        grants = (
            (
                await session.execute(
                    select(EvaluationHoldoutAnswerGrant.dataset_id).where(
                        EvaluationHoldoutAnswerGrant.workspace_id == wid,
                        EvaluationHoldoutAnswerGrant.dataset_id.in_(set(dataset_ids)),
                    )
                )
            )
            .scalars()
            .all()
            if dataset_ids
            else []
        )

        def grouped(rows):
            groups: dict[str, set] = {}
            for version_id, row_id in rows:
                groups.setdefault(str(version_id), set()).add(row_id)
            return {version: len(ids) for version, ids in groups.items()}

        by_version = grouped(exposure_rows)
        runs_by_version = grouped(run_rows)
        results_by_version = grouped(result_rows)
        return {
            "matched_case_keys": sorted(matched_cases),
            "versions": len(version_ids),
            "exposure_events": sum(by_version.values()),
            "exposures_by_version": by_version,
            "prior_runs": sum(runs_by_version.values()),
            "runs_by_version": runs_by_version,
            "case_results": sum(results_by_version.values()),
            "case_results_by_version": results_by_version,
            "answer_grants": len(set(grants)),
        }

    current = await audit(current_session, workspace_id)
    original = await audit(original_session, original_workspace_id)
    evidence_fields = ("exposure_events", "prior_runs", "case_results", "answer_grants")
    verified_zero = all(
        result.get(field) == 0 for result in (current, original) for field in evidence_fields
    )
    return {"current": current, "original": original, "verified_zero": verified_zero}
