"""Operator-only registration of sealed InterviewForge V3 external evaluations.

The installer supplies an isolated workspace, a verified actor and existing immutable
snapshots. This module never opens a paper, looks up a source tenant, invokes a
provider, or owns delivery. See freeze_plan for the transaction boundary.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.control_plane.models import User
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.workspace_rls import workspace_scope
from packages.evaluation import external
from packages.evaluation.datasets import EvaluationDatasetService, dataset_content_hash
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.pricing import FALLBACK_PRICING_REQUEST_KEY
from packages.evaluation.reproducibility import experiment_spec_hash

_SCHEMA = "interviewforge-v3"
_REQUIRED = frozenset({"evaluation_manage", "evaluation_run", "workspace_read"})


class FreezeRequest(external.ExternalPlan):
    """One sealed channel. No transport for arbitrary metadata or raw cases."""

    model_config = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True, revalidate_instances="always"
    )

    workspace_id: UUID
    actor_id: UUID
    agent_version_id: UUID
    pricing_snapshot_id: UUID
    paper_hash: external.Digest
    rubric_hash: external.Digest
    case_count: int = Field(strict=True, ge=1, le=external.MAX_TRIALS)
    server_build: external.Build
    ttl_seconds: int = Field(strict=True, ge=60, le=86400)
    resolved_spec_hash: external.Digest | None = None
    pricing_snapshot_hash: external.Digest | None = None
    fallback_pricing_snapshot_ids: tuple[UUID, ...] = ()

    def external_plan(self) -> external.ExternalPlan:
        return external.ExternalPlan.model_validate(
            self.model_dump(include=set(external.ExternalPlan.model_fields))
        )

    def budget(self) -> dict[str, Any]:
        return {
            "holdout_max_exposures": 1,
            "max_cost_amount": self.max_cost_cny,
            "max_cost_currency": "CNY",
            "max_wall_seconds": self.ttl_seconds,
        }


def case_key(request: FreezeRequest, ordinal: int) -> str:
    """Stable across changed request IDs, channels, budgets and rubric revisions."""
    if type(ordinal) is not int or not 0 <= ordinal < request.case_count:
        raise ValueError("Invalid paper ordinal.")
    return canonical_json_hash(
        {
            "schema": _SCHEMA,
            "workspace_id": str(request.workspace_id),
            "paper_hash": request.paper_hash,
            "ordinal": ordinal,
        }
    )


def _items(request: FreezeRequest) -> list[dict[str, Any]]:
    rows = []
    for ordinal in range(request.case_count):
        key = case_key(request, ordinal)
        rows.append(
            {
                "case_key": key,
                "ordinal": ordinal,
                "split": "HOLDOUT",
                "category": "KNOWLEDGE_QA",
                "input": {"question": key},
                "expected": {"answer": "sha256:" + request.paper_hash, "citations": []},
                "tags": [],
                "source_provenance": {
                    "source_kind": _SCHEMA,
                    "source_id": key,
                    "source_group_id": request.paper_hash,
                    "family_id": request.paper_hash,
                },
            }
        )
    return rows


def _check_actor(context: WorkspaceExecutionContext, request: FreezeRequest) -> None:
    if (
        not _REQUIRED.issubset(context.permissions)
        or context.workspace_id != str(request.workspace_id)
        or context.user_id != str(request.actor_id)
    ):
        raise AgentHubError("FORBIDDEN", "The evaluation actor does not match.", 403)


async def _authorize(session, context, request):
    if not await session.scalar(select(User.is_active).where(User.id == request.actor_id)):
        raise AgentHubError("FORBIDDEN", "The evaluation actor is unavailable.", 403)
    access = await TenantService().get_workspace_access(
        session, principal=context.organization.principal, workspace_id=request.workspace_id
    )
    _check_actor(access.context, request)
    if access.context.organization.organization_id != context.organization.organization_id:
        raise AgentHubError("FORBIDDEN", "The evaluation organization does not match.", 403)
    return access.context


def _check_variant(variant: EvaluationExperimentVariant, request: FreezeRequest) -> None:
    if (
        variant.workspace_id != request.workspace_id
        or variant.agent_version_id != request.agent_version_id
        or variant.pricing_snapshot_id != request.pricing_snapshot_id
        or variant.variant_metadata.get(_SCHEMA) != request.model_dump(mode="json")
        or request.resolved_spec_hash not in (None, variant.resolved_spec_hash)
        or request.pricing_snapshot_hash not in (None, variant.pricing_snapshot_hash)
    ):
        raise external.conflict()


async def _create(session, context, request, name, items):
    datasets = EvaluationDatasetService()
    service = ExperimentService()
    if service.build_identity_provider.get_build_sha() != request.server_build:
        raise external.conflict("The server build does not match the requested build.")
    dataset = await datasets.create_dataset(session, context=context, name=name)
    version = await datasets.create_version(
        session, context=context, dataset_id=dataset.id, items=items
    )
    await datasets.publish_version(
        session, context=context, dataset_id=dataset.id, version_id=version.id, strict=True
    )
    experiment = await service.create_experiment(
        session,
        context=context,
        name=name,
        description=None,
        dataset_version_id=version.id,
        split="HOLDOUT",
        purpose="HOLDOUT_VALIDATION",
        repetitions=1,
        evidence_level="REAL_PROVIDER",
        budget_policy=request.budget(),
    )
    if experiment.build_sha != request.server_build:
        raise external.conflict()
    variant = await service.add_variant(
        session,
        context=context,
        experiment_id=experiment.id,
        label=request.channel,
        ordinal=0,
        agent_version_id=request.agent_version_id,
        pricing_snapshot_id=request.pricing_snapshot_id,
        variant_metadata={
            _SCHEMA: request.model_dump(mode="json"),
            FALLBACK_PRICING_REQUEST_KEY: [str(i) for i in request.fallback_pricing_snapshot_ids],
        },
    )
    _check_variant(variant, request)
    experiment = await service.finalize_experiment(
        session, context=context, experiment_id=experiment.id
    )
    if experiment.spec_json["runtime"]["execution_policy"]["mode"] != "READ_ONLY":
        raise external.conflict("The evaluation requires a read-only execution policy.")
    return experiment, version, variant


async def _recover(session, context, request, run, items):
    """Only recover an intact V3 run. Never rebuild a missing experiment or exposure."""
    if run.created_by != request.actor_id or run.workspace_id != request.workspace_id:
        raise external.conflict()
    external.validate_plan(run)
    service = ExperimentService()
    experiment = await service.get_experiment(
        session, context=context, experiment_id=run.experiment_id, for_update=True
    )
    variants = await service.list_variants(session, context=context, experiment_id=experiment.id)
    version = await session.scalar(
        select(EvaluationDatasetVersion).where(
            EvaluationDatasetVersion.workspace_id == request.workspace_id,
            EvaluationDatasetVersion.id == run.dataset_version_id,
        )
    )
    if (
        version is None
        or version.status != "PUBLISHED"
        or version.created_by != request.actor_id
        or version.id != experiment.dataset_version_id
        or version.content_hash != dataset_content_hash(items)
        or version.content_hash != experiment.dataset_content_hash
        or version.content_hash != run.dataset_hash
        or experiment.created_by != request.actor_id
        or experiment.status != "READY"
        or experiment.build_sha != request.server_build
        or run.git_commit != request.server_build
        or experiment.budget_policy != request.budget()
        or experiment.spec_hash != run.experiment_spec_hash
        or experiment_spec_hash(experiment.spec_json) != run.experiment_spec_hash
        or len(variants) != 1
    ):
        raise external.conflict()
    _check_variant(variants[0], request)
    await service.verify_ready_bindings(session, experiment, variants=variants, run=run)
    return experiment, version, variants[0]


async def _freeze_locked(session, context, request):
    context = await _authorize(session, context, request)
    run = await session.scalar(
        select(EvaluationExperimentRun)
        .where(
            EvaluationExperimentRun.workspace_id == request.workspace_id,
            EvaluationExperimentRun.external_request_id == request.request_id,
        )
        .with_for_update()
    )
    items = _items(request)
    if run is not None:
        experiment, version, variant = await _recover(session, context, request, run, items)
    else:
        # Scope the deduplication to the paper itself, even if all other fields change.
        name = f"{_SCHEMA}-{request.paper_hash}"
        if await session.scalar(
            select(EvaluationDataset.id)
            .where(
                EvaluationDataset.workspace_id == request.workspace_id,
                EvaluationDataset.name == name,
            )
            .limit(1)
        ) or await session.scalar(
            select(EvaluationDatasetItem.id)
            .where(
                EvaluationDatasetItem.workspace_id == request.workspace_id,
                EvaluationDatasetItem.case_key == items[0]["case_key"],
            )
            .limit(1)
        ):
            raise external.conflict("This paper has already been registered.")
        experiment, version, variant = await _create(session, context, request, name, items)

    manifest = await external.register(session, context, experiment.id, request.external_plan())
    exposure = EvaluationExperimentHoldoutExposure
    if (
        manifest["exposure_index"] != 1
        or manifest["planned"] != request.case_count
        or manifest["git_commit"] != request.server_build
        or manifest["dataset_hash"] != version.content_hash
        or manifest["experiment_spec_hash"] != experiment.spec_hash
        or [t["case_key"] for t in manifest["trials"]] != [row["case_key"] for row in items]
        or not await session.scalar(
            select(exposure.id).where(
                exposure.workspace_id == request.workspace_id,
                exposure.dataset_version_id == version.id,
                exposure.experiment_id == experiment.id,
                exposure.experiment_run_id == UUID(manifest["run_id"]),
                exposure.exposure_index == 1,
                exposure.created_by == request.actor_id,
                exposure.purpose == "HOLDOUT_VALIDATION",
            )
        )
    ):
        raise external.conflict()
    return {
        **manifest,
        "experiment_id": str(experiment.id),
        "dataset_id": str(version.dataset_id),
        "dataset_version_id": str(version.id),
        "paper_hash": request.paper_hash,
        "rubric_hash": request.rubric_hash,
        "pricing_snapshot_hash": variant.pricing_snapshot_hash,
    }


async def freeze_plan(
    session: AsyncSession, *, context: WorkspaceExecutionContext, request: FreezeRequest
) -> dict[str, Any]:
    """Use a fresh dedicated PostgreSQL session at READ COMMITTED.

    The services commit independently. Bind them to savepoints under one outer
    transaction, including the external run and exposure. A transaction-scoped
    workspace lock also serializes first publication of the system read-only policy.
    """
    request = FreezeRequest.model_validate(request)
    _check_actor(context, request)
    if session.in_transaction():
        raise ValueError("A fresh evaluation session is required.")
    with workspace_scope(context):
        async with session.begin():
            connection = await session.connection()
            if (
                connection.dialect.name != "postgresql"
                or await connection.get_isolation_level() != "READ COMMITTED"
            ):
                raise ValueError("PostgreSQL READ COMMITTED is required.")
            await connection.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                {"scope": f"{_SCHEMA}:{request.workspace_id}"},
            )
            async with AsyncSession(
                bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
            ) as work:
                return await _freeze_locked(work, context, request)
