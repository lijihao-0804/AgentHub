"""EvaluationProfile lifecycle service (V2-3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring.identity import verify_profile_identity
from packages.evaluation.scoring.models import EvaluationProfile, EvaluationProfileVersion
from packages.evaluation.scoring.registry import (
    profile_config_hash,
    validate_evidence_requirements,
    validate_profile_config,
)


class EvaluationProfileService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_draft(
        self,
        *,
        workspace_id: UUID,
        created_by: UUID,
        name: str | None = None,
        profile_id: UUID | None = None,
        domain: str | None = None,
        task_kind: str | None = None,
        config: dict[str, Any],
        evidence_requirements: dict[str, Any] | None = None,
    ) -> EvaluationProfileVersion:
        normalized = validate_profile_config(config)
        normalized_evidence_requirements = validate_evidence_requirements(
            evidence_requirements or {}
        )
        if profile_id is None:
            if not name:
                raise AgentHubError(
                    "EVALUATION_PROFILE_NAME_REQUIRED", "A profile name is required.", 422
                )
            profile = EvaluationProfile(
                workspace_id=workspace_id,
                name=name,
                domain=domain,
                task_kind=task_kind,
                created_by=created_by,
            )
            self._session.add(profile)
            await self._session.flush()
        else:
            profile = await self._session.scalar(
                select(EvaluationProfile).where(
                    EvaluationProfile.workspace_id == workspace_id,
                    EvaluationProfile.id == profile_id,
                )
            )
            if profile is None:
                raise AgentHubError(
                    "EVALUATION_PROFILE_NOT_FOUND", "The profile was not found.", 404
                )
        last_revision = (
            await self._session.scalar(
                select(EvaluationProfileVersion.revision)
                .where(
                    EvaluationProfileVersion.workspace_id == workspace_id,
                    EvaluationProfileVersion.profile_id == profile.id,
                )
                .order_by(EvaluationProfileVersion.revision.desc())
                .limit(1)
            )
            or 0
        )
        version = EvaluationProfileVersion(
            workspace_id=workspace_id,
            profile_id=profile.id,
            revision=int(last_revision) + 1,
            status="DRAFT",
            scorers=normalized["scorers"],
            quality_weights=normalized["quality_weights"],
            quality_threshold=normalized.get("quality_threshold"),
            missing_policy=normalized["missing_policy"],
            aggregation=normalized["aggregation"],
            evidence_requirements=normalized_evidence_requirements,
            profile_hash=profile_config_hash(
                normalized,
                normalized_evidence_requirements,
            ),
            created_by=created_by,
        )
        self._session.add(version)
        await self._session.flush()
        return version

    async def publish(self, *, workspace_id: UUID, version_id: UUID) -> EvaluationProfileVersion:
        version = await self._session.scalar(
            select(EvaluationProfileVersion).where(
                EvaluationProfileVersion.workspace_id == workspace_id,
                EvaluationProfileVersion.id == version_id,
            )
        )
        if version is None:
            raise AgentHubError(
                "EVALUATION_PROFILE_VERSION_NOT_FOUND", "The profile version was not found.", 404
            )
        if version.status != "DRAFT":
            raise AgentHubError(
                "EVALUATION_PROFILE_VERSION_NOT_DRAFT",
                "Only a DRAFT profile version can be published.",
                409,
            )
        await require_calibrated_scorers(self._session, version, require_published=False)
        version.status = "PUBLISHED"
        version.published_at = datetime.now(UTC)
        await self._session.flush()
        return version


async def require_calibrated_scorers(
    session: AsyncSession, version: EvaluationProfileVersion, *, require_published: bool = True
) -> None:
    """Check live eligibility only at admission, never when reading historical scores.

    evidence_requirements.semantic_calibrations maps scorer IDs to immutable
    {report_id, report_hash} references. The report defines the exact judge.
    """
    from packages.evaluation.calibration.admission import evaluate_admission
    from packages.evaluation.calibration.reviews import ReviewService, report_hash

    identity = verify_profile_identity(version, require_published=require_published)
    bindings = identity.evidence_requirements.get("semantic_calibrations", {})
    service = ReviewService(session, version.workspace_id)
    for scorer in sorted(identity.scorers, key=lambda s: s.id):
        if scorer.type != "SEMANTIC_JUDGE" or scorer.role != "REQUIRED":
            continue
        failure = AgentHubError(
            "EVALUATION_CALIBRATION_REQUIRED",
            "A current matching calibrated semantic judge report is required.",
            409,
        )
        binding = bindings.get(scorer.id) if isinstance(bindings, dict) else None
        if not isinstance(binding, dict) or set(binding) != {"report_id", "report_hash"}:
            raise failure
        try:
            run = await service.get(UUID(str(binding["report_id"])), lock=True)
        except (ValueError, AgentHubError):
            raise failure from None
        if (
            run.status != "CALIBRATED"
            or not run.activated_at
            or not run.next_check_at
            or run.next_check_at <= datetime.now(UTC)
            or run.judge_config.get("profile_id") != str(version.profile_id)
            or run.judge_config.get("scorer_id") != scorer.id
            or run.judge_config.get("scorer_version") != scorer.version
            or run.report_hash != binding["report_hash"]
            or run.report_hash != report_hash(run)
            or evaluate_admission(run.metrics)["status"] != "CALIBRATED"
        ):
            raise failure
