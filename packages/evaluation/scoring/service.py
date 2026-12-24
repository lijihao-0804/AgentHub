"""EvaluationProfile lifecycle service (V2-3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring.identity import VerifiedProfileIdentity, verify_profile_identity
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
            select(EvaluationProfileVersion)
            .where(
                EvaluationProfileVersion.workspace_id == workspace_id,
                EvaluationProfileVersion.id == version_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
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
    session: AsyncSession,
    version: EvaluationProfileVersion,
    *,
    require_published: bool = True,
    manifest: dict[str, Any] | None = None,
) -> VerifiedProfileIdentity:
    """Check live eligibility only at admission, never when reading historical scores.

    evidence_requirements.semantic_calibrations maps scorer IDs to immutable
    {report_id, report_hash} references. The report defines the exact judge.
    """
    from packages.evaluation.calibration.admission import evaluate_admission
    from packages.evaluation.calibration.confidence import require_confidence
    from packages.evaluation.calibration.prediction_origin import (
        issuer_required,
        verified_for_scorer,
    )
    from packages.evaluation.calibration.reviews import ReviewService, report_hash
    from packages.evaluation.scoring.judge_v2 import calibration_prompt_version
    from packages.evaluation.scoring.registry import JUDGE_TYPES

    identity = verify_profile_identity(version, require_published=require_published)
    bindings = identity.evidence_requirements.get("semantic_calibrations", {})
    policy = identity.evidence_requirements.get("semantic_confidence")
    service = ReviewService(session, version.workspace_id)
    for scorer in sorted(identity.scorers, key=lambda s: s.id):
        if scorer.type not in JUDGE_TYPES or scorer.role != "REQUIRED":
            continue
        if scorer.type == "GROUNDEDNESS" and scorer.version == "v1":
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
        # Assigned panels are new evidence. Legacy unguarded admission must
        # not let a matching adjudication conceal two opposed initial votes.
        if policy is None and {"assigned_panel", "ballot_receipts", "assigned_at"}.intersection(
            run.review_set or {}
        ):
            raise failure
        if policy is not None:
            if scorer.version != "v2" or run.report_hash != binding["report_hash"]:
                raise failure
            require_confidence(run, policy)
        version_matches = run.judge_config.get("scorer_version") == scorer.version
        if scorer.version == "v2":
            # The offline calibration API records scorer_version=v1 for all imports.
            # Only a deliberate, full v2 scorer binding can authorize this projection.
            spec = next(s for s in identity.config["scorers"] if s["id"] == scorer.id)
            if issuer_required(version.workspace_id) or {
                "assigned_panel",
                "prediction_origin",
            }.intersection(run.review_set or {}):
                if (
                    not policy
                    or policy["mode"] != "strict-v2"
                    or not verified_for_scorer(run, spec)
                ):
                    raise failure
            version_matches = (
                run.judge_config.get("scorer_version") in {"v1", "v2"}
                and run.judge_config.get("prompt_version") == calibration_prompt_version(spec)
                and not run.judge_config.get("execution_hash")
            )
            if manifest is not None:
                from packages.evaluation.judge import judge_profile_from_manifest

                frozen = judge_profile_from_manifest(manifest)
                rubric = run.review_set["rubric"]
                version_matches = (
                    version_matches
                    and frozen is not None
                    and (
                        frozen.identity_hash == spec["judge_identity_hash"]
                        and run.judge_config.get("model") == frozen.model
                        and rubric["name"] == frozen.rubric.rubric_id
                        and rubric["version"] == str(frozen.rubric.rubric_version)
                        and rubric["dimensions"]
                        == {d.name: d.guidance for d in frozen.rubric.dimensions}
                    )
                )
        if (
            run.status != "CALIBRATED"
            or not run.activated_at
            or not run.next_check_at
            or run.next_check_at <= datetime.now(UTC)
            or run.judge_config.get("profile_id") != str(version.profile_id)
            or run.judge_config.get("scorer_id") != scorer.id
            or not version_matches
            or run.report_hash != binding["report_hash"]
            or run.report_hash != report_hash(run)
            or evaluate_admission(run.metrics)["status"] != "CALIBRATED"
        ):
            raise failure
    return identity


async def recheck_strict_run(
    session: AsyncSession, run: Any, *, scoring_run_id: UUID | None = None
) -> None:
    """Before live dispatch or a new decision only. Never re-admit historical reads."""
    from packages.evaluation.models import EvaluationExperiment
    from packages.evaluation.scoring.identity import verify_run_manifest

    failure = AgentHubError(
        "EVALUATION_PROFILE_INTEGRITY_ERROR", "Missing or mismatched frozen judge profile.", 409
    )
    profile_id = run.profile_version_id
    if scoring_run_id is not None:
        from packages.evaluation.history.models import EvaluationScoringRun

        revision = await session.scalar(
            select(EvaluationScoringRun).where(
                EvaluationScoringRun.workspace_id == run.workspace_id,
                EvaluationScoringRun.source_experiment_run_id == run.id,
                EvaluationScoringRun.id == scoring_run_id,
                EvaluationScoringRun.state == "COMPLETED",
            )
        )
        if revision is None:
            raise failure
        profile_id = revision.profile_version_id
    if profile_id is None:
        return
    version = await session.scalar(
        select(EvaluationProfileVersion)
        .where(
            EvaluationProfileVersion.workspace_id == run.workspace_id,
            EvaluationProfileVersion.id == profile_id,
        )
        .execution_options(populate_existing=True)
    )
    if version is None:
        raise failure
    experiment = await session.scalar(
        select(EvaluationExperiment).where(
            EvaluationExperiment.workspace_id == run.workspace_id,
            EvaluationExperiment.id == run.experiment_id,
        )
    )
    verify_run_manifest(run, experiment)
    if scoring_run_id is None:
        runtime = experiment.spec_json.get("runtime")
        frozen = runtime.get("profile") if isinstance(runtime, dict) else None
        if (
            not isinstance(frozen, dict)
            or frozen.get("version_id") != str(profile_id)
            or frozen.get("profile_hash") != version.profile_hash
        ):
            raise failure
    elif revision.profile_hash != version.profile_hash:
        raise failure
    if "semantic_confidence" not in (version.evidence_requirements or {}):
        # Removing the opt-in from a strict row must not bypass the frozen hash.
        from packages.evaluation.calibration.prediction_origin import issuer_required
        from packages.evaluation.scoring.registry import JUDGE_TYPES

        identity = verify_profile_identity(version, require_published=False)
        # Admission is a new decision. An older, unsigned v2 binding cannot
        # satisfy a workspace that has since required an appointed panel.
        if issuer_required(version.workspace_id) and any(
            scorer.type in JUDGE_TYPES and scorer.role == "REQUIRED" and scorer.version == "v2"
            for scorer in identity.scorers
        ):
            raise AgentHubError(
                "EVALUATION_CALIBRATION_REQUIRED",
                "A signed strict-v2 calibration is required in this workspace.",
                409,
            )
        return
    await require_calibrated_scorers(session, version, manifest=experiment.evaluator_manifest)
