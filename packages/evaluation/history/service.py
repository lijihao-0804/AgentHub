"""Append-only re-score service (V2-5, D06)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.execution_snapshot import verify_execution_binding
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.interactive_layer2 import persisted_observation
from packages.evaluation.metrics_service import EvaluationMetricsService, require_native_run
from packages.evaluation.models import EvaluationExperimentRun
from packages.evaluation.scoring.judge_v2 import historical_judge_observation


def _requires_ledger(identity) -> bool:
    return identity is not None and any(
        scorer.type == "BUSINESS_POSTCONDITION" for scorer in identity.scorers
    )


def _scoring_input_hash(rows) -> str:
    """Bind the actual scoring inputs separately from the evidence-record inventory."""
    return canonical_json_hash(
        {
            "version": 1,
            "trials": {
                str(case.id): canonical_json_hash(
                    {
                        "item_id": str(item.id),
                        "dataset_version_id": str(item.dataset_version_id),
                        "split": item.split,
                        "key": item.case_key,
                        "category": item.category,
                        "input": item.input,
                        "expected": item.expected,
                        "variant_id": str(case.experiment_variant_id),
                        "repetition_index": case.repetition_index,
                        "status": case.status,
                        "failure_code": case.failure_code,
                        "observation": case.observation,
                    }
                )
                for case, item in rows
            },
        }
    )


class ScoringRunService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _native_source(self, workspace_id: UUID, run_id: UUID) -> EvaluationExperimentRun:
        source = await self._session.scalar(
            select(EvaluationExperimentRun).where(
                EvaluationExperimentRun.workspace_id == workspace_id,
                EvaluationExperimentRun.id == run_id,
            )
        )
        if source is None:
            raise AgentHubError(
                "EVALUATION_SOURCE_RUN_NOT_FOUND", "The source experiment run was not found.", 404
            )
        require_native_run(source)
        return source

    async def _case_rows(self, workspace_id: UUID, run_id: UUID):
        from packages.evaluation.models import EvaluationDatasetItem, EvaluationExperimentCaseResult

        return list(
            (
                await self._session.execute(
                    select(EvaluationExperimentCaseResult, EvaluationDatasetItem)
                    .join(
                        EvaluationDatasetItem,
                        (
                            EvaluationDatasetItem.workspace_id
                            == EvaluationExperimentCaseResult.workspace_id
                        )
                        & (
                            EvaluationDatasetItem.id
                            == EvaluationExperimentCaseResult.dataset_item_id
                        ),
                    )
                    .where(
                        EvaluationExperimentCaseResult.workspace_id == workspace_id,
                        EvaluationExperimentCaseResult.experiment_run_id == run_id,
                    )
                    .execution_options(populate_existing=True)
                    .order_by(
                        EvaluationExperimentCaseResult.experiment_variant_id,
                        EvaluationExperimentCaseResult.dataset_item_id,
                        EvaluationExperimentCaseResult.repetition_index,
                    )
                )
            ).all()
        )

    async def _profile_version(self, *, workspace_id: UUID, profile_id: UUID):
        from packages.evaluation.scoring.models import EvaluationProfileVersion

        profile = await self._session.scalar(
            select(EvaluationProfileVersion).where(
                EvaluationProfileVersion.workspace_id == workspace_id,
                EvaluationProfileVersion.id == profile_id,
            )
        )
        if profile is None:
            raise AgentHubError(
                "EVALUATION_PROFILE_VERSION_NOT_FOUND",
                "The evaluation profile version was not found.",
                404,
            )
        return profile

    async def _frozen_profile(
        self,
        *,
        workspace_id: UUID,
        profile_id: UUID,
        expected_hash: str | None,
        manifest: dict[str, Any] | None = None,
    ):
        from packages.evaluation.scoring.service import require_calibrated_scorers

        profile = await self._profile_version(
            workspace_id=workspace_id,
            profile_id=profile_id,
        )
        if expected_hash and profile.profile_hash != expected_hash:
            raise AgentHubError(
                "EVALUATION_RESCORE_PROFILE_CHANGED",
                "The bound evaluation profile hash changed since the re-score was queued.",
                409,
            )
        return profile, await require_calibrated_scorers(self._session, profile, manifest=manifest)

    async def create_rescore(
        self,
        *,
        workspace_id: UUID,
        source_experiment_run_id: UUID,
        method_version: str,
        created_by: UUID,
        evidence_snapshot_hash: str | None,
        profile_version_id: UUID | None = None,
        profile_hash: str = "",
    ) -> EvaluationScoringRun:
        if not evidence_snapshot_hash:
            raise AgentHubError(
                "EVALUATION_RESCORE_EVIDENCE_MISSING",
                "The saved evidence required to re-score is not available.",
                409,
            )

        source = await self._native_source(workspace_id, source_experiment_run_id)
        await EvaluationMetricsService._load_experiment(self._session, workspace_id, source)
        frozen_profile = None
        if profile_version_id is not None:
            frozen_profile = await self._frozen_profile(
                workspace_id=workspace_id,
                profile_id=profile_version_id,
                expected_hash=profile_hash or None,
            )
        elif source.profile_version_id is not None:
            frozen_profile = await self._frozen_profile(
                workspace_id=workspace_id,
                profile_id=source.profile_version_id,
                expected_hash=None,
            )

        # Lock the revision stream even when there is no first row to lock.
        # Read the latest revision in a new READ COMMITTED statement after waiting.
        stream = f"evaluation-rescore:{workspace_id}:{source_experiment_run_id}"
        await self._session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(stream, 0)))
        )
        previous = await self._session.scalar(
            select(EvaluationScoringRun)
            .where(
                EvaluationScoringRun.workspace_id == workspace_id,
                EvaluationScoringRun.source_experiment_run_id == source_experiment_run_id,
            )
            .order_by(EvaluationScoringRun.revision.desc())
            .limit(1)
        )
        revision = (previous.revision + 1) if previous else 1
        snapshot = {}
        if frozen_profile and _requires_ledger(frozen_profile[1]):
            snapshot["scoring_input_hash"] = _scoring_input_hash(
                await self._case_rows(workspace_id, source_experiment_run_id)
            )
        run = EvaluationScoringRun(
            workspace_id=workspace_id,
            source_experiment_run_id=source_experiment_run_id,
            revision=revision,
            metrics_snapshot=snapshot,
            state="PENDING",
            profile_version_id=frozen_profile[0].id if frozen_profile else None,
            profile_hash=frozen_profile[1].profile_hash if frozen_profile else "",
            evidence_snapshot_hash=evidence_snapshot_hash,
            method_version=method_version,
            supersedes_scoring_run_id=previous.id if previous else None,
            created_by=created_by,
        )
        self._session.add(run)
        await self._session.flush()
        return run

    async def execute_rescore(
        self, *, workspace_id: UUID, scoring_run_id: UUID
    ) -> EvaluationScoringRun:
        """Re-score persisted cases against the exact frozen profile identity."""

        from packages.evaluation.evidence.models import EvaluationEvidenceRecord
        from packages.evaluation.interactive_semantics import (
            NATIVE_INTERACTIVE_EVALUATOR_VERSIONS,
        )
        from packages.evaluation.models import (
            EvaluationDatasetItem,
            EvaluationExperiment,
            EvaluationExperimentVariant,
        )
        from packages.evaluation.scoring.case_profile import evaluate_profile_case
        from packages.evaluation.scoring.contracts import (
            SCORING_SNAPSHOT_SCHEMA_VERSION,
            trial_result_projection,
            trial_snapshot_projection,
        )
        from packages.evaluation.scoring.profile_scoring import score_legacy_case

        scoring_run = await self._session.scalar(
            select(EvaluationScoringRun).where(
                EvaluationScoringRun.workspace_id == workspace_id,
                EvaluationScoringRun.id == scoring_run_id,
            )
        )
        if scoring_run is None:
            raise AgentHubError(
                "EVALUATION_SCORING_RUN_NOT_FOUND", "The scoring run was not found.", 404
            )
        source = await self._native_source(workspace_id, scoring_run.source_experiment_run_id)
        if scoring_run.state == "COMPLETED":
            if getattr(source, "experiment_id", None) is not None:
                await EvaluationMetricsService._load_experiment(self._session, workspace_id, source)
            return scoring_run
        experiment = await self._session.scalar(
            select(EvaluationExperiment).where(
                EvaluationExperiment.workspace_id == workspace_id,
                EvaluationExperiment.id == source.experiment_id,
            )
        )
        legacy_interactive_version: str | None = None
        if experiment is not None and isinstance(experiment.evaluator_manifest, Mapping):
            versions = experiment.evaluator_manifest.get("evaluator_versions")
            if (
                isinstance(versions, Mapping)
                and versions.get("interactive-evaluator") in NATIVE_INTERACTIVE_EVALUATOR_VERSIONS
            ):
                legacy_interactive_version = str(versions["interactive-evaluator"])

        profile_version = None
        profile_identity = None
        if scoring_run.profile_version_id is not None:
            if not scoring_run.profile_hash:
                raise AgentHubError(
                    "EVALUATION_SCORING_PROFILE_NOT_FROZEN",
                    "The scoring run has no frozen profile hash and cannot be executed.",
                    409,
                )
            profile_version, profile_identity = await self._frozen_profile(
                workspace_id=workspace_id,
                profile_id=scoring_run.profile_version_id,
                expected_hash=scoring_run.profile_hash,
                manifest=experiment.evaluator_manifest if experiment is not None else {},
            )
        elif source.profile_version_id is not None:
            raise AgentHubError(
                "EVALUATION_SCORING_PROFILE_IDENTITY_MISSING",
                "Create a new scoring run to bind the source run's published profile.",
                409,
            )

        evidence_rows = list(
            await self._session.scalars(
                select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == workspace_id,
                    EvaluationEvidenceRecord.experiment_run_id == source.id,
                )
            )
        )
        evidence_hash = canonical_json_hash(
            sorted(
                (
                    {"id": str(row.id), "kind": row.kind, "payload_hash": row.payload_hash}
                    for row in evidence_rows
                ),
                key=lambda entry: entry["id"],
            )
        )
        if evidence_hash != scoring_run.evidence_snapshot_hash or any(
            canonical_json_hash(row.payload_safe_json) != row.payload_hash for row in evidence_rows
        ):
            raise AgentHubError(
                "EVALUATION_RESCORE_EVIDENCE_CHANGED",
                "Saved evidence changed since the re-score was queued.",
                409,
            )

        from packages.evaluation.scoring.identity import verify_run_manifest

        verify_run_manifest(source, experiment)
        if source.status not in {"SUCCEEDED", "FAILED", "CANCELLED"}:
            raise AgentHubError(
                "EVALUATION_SOURCE_RUN_NOT_TERMINAL",
                "Only a terminal experiment run can be re-scored.",
                409,
            )

        rows = await self._case_rows(workspace_id, source.id)
        input_hash = _scoring_input_hash(rows) if _requires_ledger(profile_identity) else None
        if (
            input_hash is not None
            and scoring_run.metrics_snapshot.get("scoring_input_hash") != input_hash
        ):
            raise AgentHubError(
                "EVALUATION_RESCORE_EVIDENCE_CHANGED",
                "Scoring inputs changed or were not frozen when this revision was queued.",
                409,
            )
        planned_item_count = int(
            await self._session.scalar(
                select(func.count(EvaluationDatasetItem.id)).where(
                    EvaluationDatasetItem.workspace_id == workspace_id,
                    EvaluationDatasetItem.dataset_version_id == source.dataset_version_id,
                    EvaluationDatasetItem.split == source.split,
                )
            )
            or 0
        )
        await verify_execution_binding(
            self._session,
            source,
            experiment,
            items=[item for _, item in rows],
            planned=planned_item_count,
        )
        variant_ids = list(
            await self._session.scalars(
                select(EvaluationExperimentVariant.id)
                .where(
                    EvaluationExperimentVariant.workspace_id == workspace_id,
                    EvaluationExperimentVariant.experiment_id == source.experiment_id,
                )
                .order_by(EvaluationExperimentVariant.ordinal)
            )
        )
        planned_trial_count = planned_item_count * len(variant_ids) * source.repetitions
        planned_variant_count = planned_item_count * source.repetitions
        if (
            profile_identity is not None
            and experiment is not None
            and any(item.category == "INTERACTIVE" for _case, item in rows)
        ):
            from packages.evaluation.scoring.legacy import (
                validate_profile_interactive_manifest,
            )

            validate_profile_interactive_manifest(
                profile_identity.config,
                experiment.evaluator_manifest,
            )

        successes = 0
        scored_trials = 0
        execution_success = 0
        failures_by_code: Counter[str] = Counter()
        qualities: list[float] = []
        trials: list[dict[str, Any]] = []
        by_variant: dict[str, dict[str, Any]] = {
            str(variant_id): {
                "case_count": 0,
                "planned_case_count": planned_variant_count,
                "scored_case_count": 0,
                "execution_success_count": 0,
                "success_count": 0,
                "safety_fail_count": 0,
                "failures_by_code": {},
            }
            for variant_id in variant_ids
        }
        variant_qualities: dict[str, list[float]] = {}
        for case, item in rows:
            variant_key = str(case.experiment_variant_id)
            variant_stat = by_variant.setdefault(
                variant_key,
                {
                    "case_count": 0,
                    "planned_case_count": planned_variant_count,
                    "scored_case_count": 0,
                    "execution_success_count": 0,
                    "success_count": 0,
                    "safety_fail_count": 0,
                    "failures_by_code": {},
                },
            )
            variant_stat["case_count"] += 1
            result = None
            if case.status != "SUCCEEDED":
                failure_code = case.failure_code or "EXECUTION_NOT_SUCCEEDED"
                failures_by_code[failure_code] += 1
                variant_failures = variant_stat["failures_by_code"]
                variant_failures[failure_code] = variant_failures.get(failure_code, 0) + 1
            else:
                execution_success += 1
                variant_stat["execution_success_count"] += 1
                observation = persisted_observation(
                    case, item, experiment.evaluator_manifest if experiment is not None else None
                )
                if profile_identity is not None:
                    observation = await historical_judge_observation(
                        item,
                        observation,
                        experiment.evaluator_manifest if experiment is not None else {},
                        profile_identity.config,
                    )
                    result = evaluate_profile_case(
                        item,
                        observation,
                        profile_identity.config,
                    )
                else:
                    result = score_legacy_case(
                        item.category,
                        item.expected,
                        observation,
                        interactive_version=legacy_interactive_version,
                    )
                scored_trials += 1
                variant_stat["scored_case_count"] += 1
                if result.task_success == "PASS":
                    successes += 1
                    variant_stat["success_count"] += 1
                if result.safety_verdict == "FAIL":
                    variant_stat["safety_fail_count"] += 1
                if result.quality_score is not None:
                    qualities.append(result.quality_score)
                    variant_qualities.setdefault(variant_key, []).append(result.quality_score)
            trials.append(
                trial_result_projection(
                    case_result_id=str(case.id),
                    dataset_item_id=str(item.id),
                    variant_id=variant_key,
                    case_key=item.case_key,
                    category=item.category,
                    repetition_index=case.repetition_index,
                    execution_status=str(case.status),
                    execution_failure_code=case.failure_code,
                    score_result=result,
                )
            )

        count = len(rows)
        for variant_key, variant_stat in by_variant.items():
            variant_count = variant_stat["planned_case_count"]
            variant_stat["task_success_rate"] = (
                variant_stat["success_count"] / variant_count if variant_count else None
            )
            variant_stat["score_coverage"] = (
                variant_stat["scored_case_count"] / variant_count if variant_count else None
            )
            variant_quality_values = variant_qualities.get(variant_key) or []
            variant_stat["profile_quality_score_mean"] = (
                sum(variant_quality_values) / len(variant_quality_values)
                if variant_quality_values
                else None
            )

        scoring_run.metrics_snapshot = {
            "schema_version": SCORING_SNAPSHOT_SCHEMA_VERSION,
            "case_count": count,
            "planned_trial_count": planned_trial_count,
            "scored_trial_count": scored_trials,
            "score_coverage": (
                scored_trials / planned_trial_count if planned_trial_count else None
            ),
            "task_success_count": successes,
            "task_success_rate": (successes / planned_trial_count if planned_trial_count else None),
            "execution_success_count": execution_success,
            "execution_coverage": (
                execution_success / planned_trial_count if planned_trial_count else None
            ),
            "failed_trial_count": sum(failures_by_code.values()),
            "failures_by_code": dict(sorted(failures_by_code.items())),
            "per_variant": by_variant,
            "quality_score_mean": (sum(qualities) / len(qualities)) if qualities else None,
            "trial_snapshot": trial_snapshot_projection(trials),
            "scoring_version": (
                profile_identity.hash_schema_version
                if profile_identity is not None
                else "legacy-v1"
            ),
            "profile_version_id": str(profile_version.id) if profile_version else None,
            "profile_hash": profile_identity.profile_hash if profile_identity else None,
            "profile_hash_schema_version": (
                profile_identity.hash_schema_version if profile_identity else None
            ),
            "evidence_requirements_hash": (
                profile_identity.evidence_requirements_hash if profile_identity else None
            ),
            "scorers": [
                {
                    "scorer_id": scorer.id,
                    "type": scorer.type,
                    "version": scorer.version,
                    "implementation": scorer.implementation,
                    "config_hash": scorer.config_hash,
                }
                for scorer in (profile_identity.scorers if profile_identity else ())
            ],
            **({"scoring_input_hash": input_hash} if input_hash else {}),
            "evidence_snapshot_hash": evidence_hash,
            "method_version": scoring_run.method_version,
        }
        scoring_run.state = "COMPLETED"
        await self._session.flush()
        return scoring_run
