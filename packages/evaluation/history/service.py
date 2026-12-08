"""Append-only re-score service (V2-5, D06)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.history.models import EvaluationScoringRun


class ScoringRunService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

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
        run = EvaluationScoringRun(
            workspace_id=workspace_id,
            source_experiment_run_id=source_experiment_run_id,
            revision=revision,
            state="PENDING",
            profile_version_id=profile_version_id,
            profile_hash=profile_hash,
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
        """Actually re-score a run from persisted case results; verify the evidence snapshot.

        Idempotent: a COMPLETED scoring run is returned unchanged.
        """
        from sqlalchemy import select as sa_select

        from packages.core.canonical.json_hash import canonical_json_hash
        from packages.core.errors.exceptions import AgentHubError
        from packages.evaluation.evidence.models import EvaluationEvidenceRecord
        from packages.evaluation.models import (
            EvaluationDatasetItem,
            EvaluationExperimentCaseResult,
            EvaluationExperimentRun,
        )
        from packages.evaluation.scoring.case_profile import evaluate_profile_case
        from packages.evaluation.scoring.models import EvaluationProfileVersion
        from packages.evaluation.scoring.profile_scoring import score_legacy_case

        scoring_run = await self._session.scalar(
            sa_select(EvaluationScoringRun).where(
                EvaluationScoringRun.workspace_id == workspace_id,
                EvaluationScoringRun.id == scoring_run_id,
            )
        )
        if scoring_run is None:
            raise AgentHubError(
                "EVALUATION_SCORING_RUN_NOT_FOUND", "The scoring run was not found.", 404
            )
        if scoring_run.state == "COMPLETED":
            return scoring_run
        source = await self._session.scalar(
            sa_select(EvaluationExperimentRun).where(
                EvaluationExperimentRun.workspace_id == workspace_id,
                EvaluationExperimentRun.id == scoring_run.source_experiment_run_id,
            )
        )
        if source is None:
            raise AgentHubError(
                "EVALUATION_SOURCE_RUN_NOT_FOUND", "The source experiment run was not found.", 404
            )
        # Verify saved evidence has not drifted since the re-score was queued.
        evidence_rows = list(
            await self._session.scalars(
                sa_select(EvaluationEvidenceRecord).where(
                    EvaluationEvidenceRecord.workspace_id == workspace_id,
                    EvaluationEvidenceRecord.experiment_run_id == source.id,
                )
            )
        )
        evidence_hash = canonical_json_hash(
            sorted(
                (
                    {"id": str(r.id), "kind": r.kind, "payload_hash": r.payload_hash}
                    for r in evidence_rows
                ),
                key=lambda entry: entry["id"],
            )
        )
        if evidence_hash != scoring_run.evidence_snapshot_hash:
            raise AgentHubError(
                "EVALUATION_RESCORE_EVIDENCE_CHANGED",
                "Saved evidence changed since the re-score was queued.",
                409,
            )
        profile_version = None
        profile_id = scoring_run.profile_version_id or getattr(source, "profile_version_id", None)
        if profile_id is not None:
            profile_version = await self._session.scalar(
                sa_select(EvaluationProfileVersion).where(
                    EvaluationProfileVersion.workspace_id == workspace_id,
                    EvaluationProfileVersion.id == profile_id,
                )
            )
            if (
                profile_version is not None
                and scoring_run.profile_hash
                and profile_version.profile_hash != scoring_run.profile_hash
            ):
                raise AgentHubError(
                    "EVALUATION_RESCORE_PROFILE_CHANGED",
                    "The bound evaluation profile hash changed since the re-score was queued.",
                    409,
                )
        rows = list(
            (
                await self._session.execute(
                    sa_select(EvaluationExperimentCaseResult, EvaluationDatasetItem)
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
                        EvaluationExperimentCaseResult.experiment_run_id == source.id,
                    )
                )
            ).all()
        )
        successes = 0
        execution_success = 0
        failed_cases = 0
        qualities: list[float] = []
        by_variant: dict[str, dict[str, Any]] = {}
        variant_qualities: dict[str, list[float]] = {}
        for case, item in rows:
            variant_key = str(case.experiment_variant_id)
            variant_stat = by_variant.setdefault(
                variant_key,
                {
                    "case_count": 0,
                    "execution_success_count": 0,
                    "success_count": 0,
                    "safety_fail_count": 0,
                },
            )
            variant_stat["case_count"] += 1
            if case.status != "SUCCEEDED":
                failed_cases += 1
                continue
            execution_success += 1
            variant_stat["execution_success_count"] += 1
            if profile_version is not None:
                result = evaluate_profile_case(
                    item,
                    case.observation,
                    {
                        "scorers": profile_version.scorers,
                        "quality_weights": profile_version.quality_weights,
                        "quality_threshold": profile_version.quality_threshold,
                    },
                )
                if result.task_success == "PASS":
                    successes += 1
                    variant_stat["success_count"] += 1
                if result.safety_verdict == "FAIL":
                    variant_stat["safety_fail_count"] += 1
                if result.quality_score is not None:
                    qualities.append(result.quality_score)
                    variant_qualities.setdefault(variant_key, []).append(result.quality_score)
            else:
                result = score_legacy_case(item.category, item.expected, case.observation)
                if result.task_success == "PASS":
                    successes += 1
                    variant_stat["success_count"] += 1
        count = len(rows)
        for variant_key, variant_stat in by_variant.items():
            variant_count = variant_stat["case_count"]
            variant_stat["task_success_rate"] = (
                variant_stat["success_count"] / variant_count if variant_count else None
            )
            vq = variant_qualities.get(variant_key) or []
            variant_stat["profile_quality_score_mean"] = (sum(vq) / len(vq)) if vq else None
        scoring_run.metrics_snapshot = {
            "case_count": count,
            "task_success_count": successes,
            "task_success_rate": (successes / count) if count else None,
            "execution_success_count": execution_success,
            "execution_coverage": (execution_success / count) if count else None,
            "failed_case_count": failed_cases,
            "per_variant": by_variant,
            "quality_score_mean": (sum(qualities) / len(qualities)) if qualities else None,
            "scoring_version": "profile-v1" if profile_version is not None else "legacy-v1",
            "profile_hash": profile_version.profile_hash if profile_version is not None else None,
            "evidence_snapshot_hash": evidence_hash,
            "method_version": scoring_run.method_version,
        }
        scoring_run.state = "COMPLETED"
        await self._session.flush()
        return scoring_run
