"""Append-only re-score service (V2-5, D06)."""

from __future__ import annotations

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
