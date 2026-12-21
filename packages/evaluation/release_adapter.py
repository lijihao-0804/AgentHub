"""Verify release eligibility under the caller's locks, without owning the transaction."""

from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.release_contract import (
    QualifiedRelease,
    ReleaseEvidence,
    ReleaseVariant,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.env_registry import EvaluationEnvironmentProfile
from packages.evaluation.evidence.service import EvidenceService
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationExperimentVariant
from packages.evaluation.policy.binding import _version_is_intact
from packages.evaluation.policy.models import EvaluationExecutionPolicyVersion
from packages.evaluation.release_gate import (
    RELEASE_GATE_METHOD_VERSION,
    EvaluationReleaseGateService,
)
from packages.evaluation.reproducibility import normalize_knowledge_snapshots
from packages.evaluation.scoring.identity import verify_profile_identity
from packages.evaluation.scoring.models import EvaluationProfileVersion


def _variant(variant: EvaluationExperimentVariant) -> ReleaseVariant:
    snapshots = normalize_knowledge_snapshots(variant.effective_knowledge_snapshots)
    return ReleaseVariant(
        variant.agent_version_id, variant.resolved_spec_hash, canonical_json_hash(snapshots)
    )


class ReleaseQualification:
    async def require_policy(
        self, session: AsyncSession, context: WorkspaceExecutionContext, policy_id: UUID
    ) -> None:
        await EvaluationReleaseGateService().get_policy(
            session, context=context, policy_id=policy_id
        )

    async def qualify(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        policy_id: UUID,
        run_id: UUID,
        comparison_id: UUID,
        decision_id: UUID,
    ) -> QualifiedRelease:
        experiments = ExperimentService()
        run, exposure = await experiments.get_run(session, context=context, run_id=run_id)
        if (
            run.status != "SUCCEEDED"
            or run.split != "HOLDOUT"
            or run.purpose != "RELEASE_GATE"
            or exposure is None
        ):
            raise AgentHubError(
                "AGENT_RELEASE_HOLDOUT_REQUIRED",
                "A completed, recorded HOLDOUT release run is required.",
                409,
            )
        comparison = await EvaluationMetricsService().get_comparison(
            session, context=context, run_id=run_id, comparison_id=comparison_id
        )
        # Phase 3: activation requires the run to carry a frozen, intact runtime binding.
        if run.execution_policy_version_id is None:
            raise AgentHubError(
                "AGENT_RELEASE_POLICY_BINDING_REQUIRED",
                "The release run is not bound to a frozen execution policy.",
                409,
            )

        policy_version = await session.scalar(
            select(EvaluationExecutionPolicyVersion).where(
                EvaluationExecutionPolicyVersion.workspace_id == run.workspace_id,
                EvaluationExecutionPolicyVersion.id == run.execution_policy_version_id,
            )
        )
        if (
            policy_version is None
            or policy_version.status != "PUBLISHED"
            or not _version_is_intact(policy_version)
        ):
            raise AgentHubError(
                "AGENT_RELEASE_POLICY_BINDING_INVALID",
                "The frozen execution policy is missing, unpublished or tampered.",
                409,
            )
        experiment = await experiments.get_experiment(
            session, context=context, experiment_id=run.experiment_id
        )
        runtime = (experiment.spec_json or {}).get("runtime")
        # A published version can be intact yet belong to a different experiment.
        # Check absent optional bindings too, before skipping their validation.
        if (
            not isinstance(runtime, Mapping)
            or runtime.get("execution_policy")
            != {
                "version_id": str(policy_version.id),
                "policy_hash": policy_version.policy_hash,
                "mode": policy_version.mode,
            }
            or ("profile" in runtime) != (run.profile_version_id is not None)
            or ("environment" in runtime) != (run.environment_profile_version_id is not None)
            or canonical_json_hash(runtime.get("budget_policy", {}))
            != canonical_json_hash(run.budget_policy)
        ):
            raise AgentHubError(
                "AGENT_RELEASE_RUNTIME_BINDING_INVALID",
                "The release run differs from the frozen experiment runtime.",
                409,
            )
        if run.profile_version_id is not None:
            profile = await session.scalar(
                select(EvaluationProfileVersion).where(
                    EvaluationProfileVersion.workspace_id == run.workspace_id,
                    EvaluationProfileVersion.id == run.profile_version_id,
                )
            )
            if profile is None or profile.status != "PUBLISHED":
                raise AgentHubError(
                    "AGENT_RELEASE_PROFILE_BINDING_INVALID",
                    "The frozen evaluation profile is missing or unpublished.",
                    409,
                )
            identity = verify_profile_identity(profile)
            frozen_profile = runtime.get("profile")
            if (
                not isinstance(frozen_profile, Mapping)
                or frozen_profile.get("version_id") != str(run.profile_version_id)
                or frozen_profile.get("profile_hash") != identity.profile_hash
            ):
                raise AgentHubError(
                    "AGENT_RELEASE_PROFILE_BINDING_INVALID",
                    "The assessment profile differs from the frozen experiment profile.",
                    409,
                )
        if run.environment_profile_version_id is not None:
            environment = await session.scalar(
                select(EvaluationEnvironmentProfile).where(
                    EvaluationEnvironmentProfile.workspace_id == run.workspace_id,
                    EvaluationEnvironmentProfile.id == run.environment_profile_version_id,
                )
            )
            frozen_environment = runtime.get("environment")
            if (
                environment is None
                or environment.status != "PUBLISHED"
                or not isinstance(frozen_environment, Mapping)
                or frozen_environment.get("version_id") != str(environment.id)
                or frozen_environment.get("snapshot_hash")
                != canonical_json_hash(
                    {
                        "kind": environment.kind,
                        "version": environment.version,
                        "capability_manifest": environment.capability_manifest,
                        "resource_scope": environment.resource_scope,
                    }
                )
            ):
                raise AgentHubError(
                    "AGENT_RELEASE_ENV_BINDING_INVALID",
                    "The environment profile is missing, unpublished or differs from the snapshot.",
                    409,
                )
        gates = EvaluationReleaseGateService()
        decision = await gates.get_decision(
            session,
            context=context,
            run_id=run_id,
            comparison_id=comparison_id,
            policy_id=policy_id,
            lock_for_activation=True,
        )
        if decision.id != decision_id:
            raise AgentHubError(
                "AGENT_RELEASE_GATE_DECISION_CHANGED",
                "Read the latest gate decision for the configured policy and try again.",
                409,
            )
        if decision.status != "PASS":
            raise AgentHubError(
                "AGENT_RELEASE_GATE_NOT_PASSED", "The designated gate must pass.", 409
            )
        if decision.evidence_assessment_id is None or not decision.evidence_assessment_hash:
            raise AgentHubError(
                "AGENT_RELEASE_EVIDENCE_ASSESSMENT_REQUIRED",
                "The release decision is not bound to a verified evidence assessment.",
                409,
            )
        if decision.method_version != RELEASE_GATE_METHOD_VERSION:
            raise AgentHubError(
                "AGENT_RELEASE_GATE_METHOD_UNSUPPORTED",
                "Create a gate decision using the current release method.",
                409,
            )

        policy = await gates.get_policy(session, context=context, policy_id=policy_id)
        facts_hash = await EvidenceService(session).require_release_evidence(
            run=run,
            assessment_id=decision.evidence_assessment_id,
            assessment_hash=decision.evidence_assessment_hash,
            policy=policy.policy_json,
        )
        if decision.scoring_run_id is not None:
            scoring_run = await session.scalar(
                select(EvaluationScoringRun).where(
                    EvaluationScoringRun.workspace_id == run.workspace_id,
                    EvaluationScoringRun.id == decision.scoring_run_id,
                    EvaluationScoringRun.source_experiment_run_id == run.id,
                )
            )
            if (
                scoring_run is None
                or scoring_run.state != "COMPLETED"
                or scoring_run.evidence_snapshot_hash != facts_hash
                or (scoring_run.metrics_snapshot or {}).get("evidence_snapshot_hash") != facts_hash
                or (scoring_run.metrics_snapshot or {}).get("profile_hash")
                != (scoring_run.profile_hash or None)
            ):
                raise AgentHubError(
                    "AGENT_RELEASE_SCORING_EVIDENCE_MISMATCH",
                    "The scoring revision and assessment must bind the same evidence snapshot.",
                    409,
                )
        baseline_variant, candidate_variant = await experiments.verify_release_variants(
            session,
            context=context,
            run=run,
            variant_ids=(comparison.baseline_variant_id, comparison.candidate_variant_id),
        )
        evidence = ReleaseEvidence(
            workspace_id=decision.workspace_id,
            policy_id=decision.policy_id,
            run_id=run.id,
            comparison_id=decision.comparison_id,
            decision_id=decision.id,
            baseline=_variant(baseline_variant),
            candidate=_variant(candidate_variant),
            assessment_hash=decision.evidence_assessment_hash,
            facts_hash=facts_hash,
        )
        return QualifiedRelease(evidence, evidence.binding_hash())
