"""Trusted evaluation run binding + identity restore (V2-1b, D01).

A dispatch decision must never trust a client-supplied `execution_origin` or binding JSON.
The trusted binding is persisted when the evaluation run is prepared and reloaded from the
DB at dispatch time; a missing or corrupt binding fails closed.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.run_governance import lock_origin_for_binding, mark_evaluation_run
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.policy.models import (
    EvaluationExecutionPolicyVersion,
    EvaluationRunBinding,
)
from packages.evaluation.policy.policy import policy_version_hash


def logical_action_uuid(key: str | None) -> UUID | None:
    """Approval keys are logical UUIDs. Keep opaque legacy keys out of UUID columns."""
    if not key:
        return None
    try:
        return UUID(key)
    except ValueError:
        return None


def _version_material(version: EvaluationExecutionPolicyVersion) -> dict[str, Any]:
    return {
        "mode": version.mode,
        "tool_rules": version.tool_rules,
        "allowed_resource_scopes": version.allowed_resource_scopes,
        "allowed_connection_ids": version.allowed_connection_ids,
        "effect_allowlist": version.effect_allowlist,
        "network_policy_ref": version.network_policy_ref,
        "environment_profile_ref": version.environment_profile_ref,
        "limits": version.limits,
    }


def _version_is_intact(version: EvaluationExecutionPolicyVersion) -> bool:
    return policy_version_hash(_version_material(version)) == version.policy_hash


async def _load_version(
    session: AsyncSession, workspace_id: UUID, policy_version_id: UUID
) -> EvaluationExecutionPolicyVersion | None:
    return await session.scalar(
        select(EvaluationExecutionPolicyVersion)
        .where(
            EvaluationExecutionPolicyVersion.workspace_id == workspace_id,
            EvaluationExecutionPolicyVersion.id == policy_version_id,
        )
        .execution_options(populate_existing=True)
    )


async def load_binding(
    session: AsyncSession, *, workspace_id: UUID, agent_run_id: UUID, lock: bool = False
) -> EvaluationRunBinding | None:
    statement = select(EvaluationRunBinding).where(
        EvaluationRunBinding.workspace_id == workspace_id,
        EvaluationRunBinding.agent_run_id == agent_run_id,
    )
    if lock:
        statement = statement.with_for_update()
    # An earlier lease generation may still be present in this identity map.
    return await session.scalar(statement.execution_options(populate_existing=True))


class _CaseLink(NamedTuple):
    case_id: UUID
    experiment_run_id: UUID
    policy_version_id: UUID | None


def evidence_scope(
    binding: EvaluationRunBinding | None,
    link: _CaseLink | None,
    *,
    workspace_id: UUID,
    run_id: UUID,
    actor_id: UUID,
) -> str:
    identity = {
        "workspace": str(workspace_id),
        "run": str(run_id),
        "caller": str(actor_id),
        "link": {
            "case": str(link.case_id),
            "experiment": str(link.experiment_run_id),
            "policy": str(link.policy_version_id),
        }
        if link is not None
        else None,
    }
    if binding is None:
        if link is None or link.policy_version_id is not None:
            raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
        return canonical_json_hash(identity)
    return canonical_json_hash(
        {
            **identity,
            "binding": str(binding.id),
            "experiment": str(binding.experiment_run_id),
            "case": str(binding.case_result_id),
            "policy": str(binding.policy_version_id),
            "hash": binding.policy_hash,
            "actor": str(binding.principal_id),
            "environment": str(binding.environment_instance_id),
            "fence": binding.lease_fence,
            "origin": binding.origin,
        }
    )


async def linked_experiment(
    session: AsyncSession, *, workspace_id: UUID, agent_run_id: UUID
) -> _CaseLink | None:
    """Only a real, unambiguous case link can establish pre-policy compatibility."""
    from packages.evaluation.models import EvaluationExperiment as Experiment
    from packages.evaluation.models import EvaluationExperimentCaseResult as Case
    from packages.evaluation.models import EvaluationExperimentRun as ExperimentRun
    from packages.evaluation.models import InteractiveEpisodeTurn as Turn

    # Later interactive turns belong to the same case even when the case row
    # itself points at another turn. Collapse only identical case IDs.
    case_ids = (
        select(Case.id)
        .where(Case.workspace_id == workspace_id, Case.agent_run_id == agent_run_id)
        .union(
            select(Turn.case_id).where(
                Turn.workspace_id == workspace_id, Turn.agent_run_id == agent_run_id
            )
        )
    )
    rows = (
        await session.execute(
            select(
                Case.id,
                ExperimentRun.id,
                ExperimentRun.execution_policy_version_id,
                Experiment.execution_policy_version_id,
            )
            .select_from(Case)
            .join(ExperimentRun, Case.experiment_run_id == ExperimentRun.id)
            .join(Experiment, Experiment.id == ExperimentRun.experiment_id)
            .where(
                Case.workspace_id == workspace_id,
                Case.id.in_(case_ids),
                ExperimentRun.workspace_id == workspace_id,
                Experiment.workspace_id == workspace_id,
            )
            .limit(2)
        )
    ).all()
    if not rows:
        return None
    case_id, experiment_run_id, policy_id, declared_id = rows[0]
    if len(rows) > 1 or policy_id != declared_id:
        raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Inconsistent evaluation case.", 409)
    return _CaseLink(case_id, experiment_run_id, policy_id)


async def validate_binding_identity(
    session: AsyncSession,
    binding: EvaluationRunBinding,
    link: _CaseLink | None,
    *,
    actor_id: UUID,
) -> None:
    """Use the same identity and version checks at dispatch and receipt time."""
    if (binding.principal_id is not None and binding.principal_id != actor_id) or (
        link is not None
        and (
            link.experiment_run_id != binding.experiment_run_id
            or link.policy_version_id != binding.policy_version_id
            or binding.case_result_id not in (None, link.case_id)
        )
    ):
        raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Evaluation identity mismatch.", 409)
    await _validated_version(session, binding)


async def restore_run_origin(
    session: AsyncSession, *, workspace_id: UUID, agent_run_id: UUID, actor_id: UUID
) -> str:
    """Restore origin independently of the resumer. Never grant permissions here."""
    from packages.agent_runtime.models import AgentRun, RunStep

    binding = await load_binding(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
    link = await linked_experiment(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
    if binding is not None:
        await validate_binding_identity(session, binding, link, actor_id=actor_id)
        return "EVALUATION"
    if link is not None and link.policy_version_id is None:
        # Historical synthetic runs retain tool semantics, never online side effects.
        return "EVALUATION"
    # A standalone evaluation can lose its binding even before its case is linked.
    # The preparation marker can only deny dispatch, never authorize one.
    if (
        link is not None
        or await session.scalar(
            select(AgentRun.id)
            .where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.id == agent_run_id,
                AgentRun.is_evaluation.is_(True),
            )
            .union_all(
                select(RunStep.id).where(
                    RunStep.workspace_id == workspace_id,
                    RunStep.agent_run_id == agent_run_id,
                    RunStep.kind == "PREPARE",
                    RunStep.safe_metadata["evaluation"].as_boolean().is_(True),
                )
            )
            .limit(1)
        )
        is not None
    ):
        raise AgentHubError("EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409)
    return "API"


async def create_or_get_binding(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    experiment_run_id: UUID,
    agent_run_id: UUID,
    policy_version_id: UUID,
    case_result_id: UUID | None = None,
    environment_instance_id: UUID | None = None,
    lease_fence: int | None = None,
    principal_id: UUID | None = None,
) -> EvaluationRunBinding:
    """Persist (or return existing) trusted binding for an evaluation agent run."""
    version = await _load_version(session, workspace_id, policy_version_id)
    if version is None:
        raise AgentHubError(
            "EVALUATION_POLICY_VERSION_NOT_FOUND", "The policy version was not found.", 404
        )
    if version.status != "PUBLISHED":
        raise AgentHubError(
            "EVALUATION_POLICY_VERSION_NOT_PUBLISHED",
            "Only a published policy version can bind a run.",
            409,
        )
    if not _version_is_intact(version):
        raise AgentHubError(
            "EVALUATION_POLICY_VERSION_CORRUPT", "The policy version hash is invalid.", 409
        )
    await lock_origin_for_binding(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
    existing = await load_binding(
        session, workspace_id=workspace_id, agent_run_id=agent_run_id, lock=True
    )
    if existing is not None:
        if existing.origin != "EVALUATION" or (
            existing.policy_version_id == policy_version_id
            and existing.policy_hash != version.policy_hash
        ):
            raise AgentHubError("EVALUATION_BINDING_CORRUPT", "Invalid evaluation binding.", 409)
        if (
            existing.policy_version_id != policy_version_id
            or existing.experiment_run_id != experiment_run_id
            or (
                case_result_id is not None and existing.case_result_id not in (None, case_result_id)
            )
            or existing.environment_instance_id != environment_instance_id
            # Legacy callers can look up an existing binding without supplying a
            # principal. Never let that lookup attach a case or change a fence.
            or (
                existing.principal_id != principal_id
                and (
                    principal_id is not None
                    or case_result_id is not None
                    or lease_fence is not None
                    or environment_instance_id is not None
                )
            )
        ):
            raise AgentHubError(
                "EVALUATION_BINDING_CONFLICT",
                "The agent run is already bound to a different execution identity.",
                409,
            )
        if lease_fence is not None:
            if existing.lease_fence is not None and lease_fence < existing.lease_fence:
                raise AgentHubError(
                    "EVALUATION_BINDING_STALE_FENCE",
                    "An older worker generation cannot rebind this evaluation run.",
                    409,
                )
            if existing.lease_fence != lease_fence:
                # Worker B took over with a newer generation: old permits must go stale.
                existing.lease_fence = lease_fence
                await session.flush()
        if case_result_id is not None and existing.case_result_id != case_result_id:
            existing.case_result_id = case_result_id
            await session.flush()
        await mark_evaluation_run(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
        return existing
    binding = EvaluationRunBinding(
        workspace_id=workspace_id,
        experiment_run_id=experiment_run_id,
        case_result_id=case_result_id,
        agent_run_id=agent_run_id,
        policy_version_id=policy_version_id,
        policy_hash=version.policy_hash,
        environment_instance_id=environment_instance_id,
        lease_fence=lease_fence,
        origin="EVALUATION",
        principal_id=principal_id,
    )
    session.add(binding)
    await session.flush()
    await mark_evaluation_run(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
    return binding


async def resolve_trusted_context(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    agent_run_id: UUID,
    client_claims: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the trusted evaluation context from the DB binding only.

    ``client_claims`` (including any ``execution_origin`` string) is accepted for API
    symmetry but is IGNORED for trust. Missing binding -> EVALUATION_BINDING_MISSING;
    tampered version/binding hash -> EVALUATION_BINDING_CORRUPT.
    """
    binding = await load_binding(session, workspace_id=workspace_id, agent_run_id=agent_run_id)
    if binding is None:
        raise AgentHubError(
            "EVALUATION_BINDING_MISSING",
            "No trusted evaluation binding exists for this run.",
            409,
        )
    version = await _validated_version(session, binding)
    return {
        "origin": "EVALUATION",
        "run_binding_id": str(binding.id),
        "workspace_id": str(binding.workspace_id),
        "experiment_run_id": str(binding.experiment_run_id),
        "case_result_id": str(binding.case_result_id) if binding.case_result_id else None,
        "agent_run_id": str(binding.agent_run_id),
        "policy_version_id": str(binding.policy_version_id),
        "policy_hash": binding.policy_hash,
        "mode": version.mode,
        "environment_instance_id": (
            str(binding.environment_instance_id) if binding.environment_instance_id else None
        ),
        "lease_fence": binding.lease_fence,
        "principal_id": str(binding.principal_id) if binding.principal_id else None,
    }


async def _validated_version(
    session: AsyncSession, binding: EvaluationRunBinding
) -> EvaluationExecutionPolicyVersion:
    version = await _load_version(session, binding.workspace_id, binding.policy_version_id)
    if (
        binding.origin != "EVALUATION"
        or version is None
        or version.policy_hash != binding.policy_hash
        or not _version_is_intact(version)
    ):
        raise AgentHubError(
            "EVALUATION_BINDING_CORRUPT", "The evaluation binding is inconsistent.", 409
        )
    if version.status != "PUBLISHED":
        raise AgentHubError(
            "EVALUATION_POLICY_VERSION_NOT_PUBLISHED",
            "The bound policy version is not published.",
            409,
        )
    return version
