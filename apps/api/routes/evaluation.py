from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.dependencies import get_db_session
from apps.api.knowledge_dependencies import get_experiment_run_queue, get_workspace_context
from apps.api.schemas.evaluation import (
    EvaluationAblationResponse,
    EvaluationCaseEvidenceResponse,
    EvaluationCaseResultListResponse,
    EvaluationCaseResultResponse,
    EvaluationComparisonCreateRequest,
    EvaluationComparisonResponse,
    EvaluationDatasetCreateRequest,
    EvaluationDatasetItemResponse,
    EvaluationDatasetListResponse,
    EvaluationDatasetResponse,
    EvaluationDatasetVersionCreateRequest,
    EvaluationDatasetVersionDetailResponse,
    EvaluationDatasetVersionFromRunRequest,
    EvaluationDatasetVersionResponse,
    EvaluationEvidenceTaskSuccessResponse,
    EvaluationExperimentCreateRequest,
    EvaluationExperimentDetailResponse,
    EvaluationExperimentListResponse,
    EvaluationExperimentResponse,
    EvaluationExperimentRunProgressResponse,
    EvaluationExperimentRunResponse,
    EvaluationExperimentVariantCreateRequest,
    EvaluationExperimentVariantResponse,
    EvaluationReleaseGateCreateRequest,
    EvaluationReleaseGateDecisionResponse,
    EvaluationReleaseGatePolicyCreateRequest,
    EvaluationReleaseGatePolicyResponse,
    PairedSuccessResponse,
    PricingSnapshotCreateRequest,
    PricingSnapshotResponse,
)
from packages.agent_runtime.models import AgentVersion
from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.ablation import EvaluationAblationService
from packages.evaluation.evidence_view import EvaluationEvidenceViewService
from packages.evaluation.evolution import TrajectoryOutcome, attribute_failure_layer
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.failure_attribution import (
    FailureAttributionRecord,
    build_evolution_report,
)
from packages.evaluation.judge import FrozenJudgeEnsemble, FrozenJudgeProfile, freeze_judge_profile
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.model_config import EvaluationModelConfigService
from packages.evaluation.models import EvaluationCaseResultStatus, EvaluationDatasetVersion
from packages.evaluation.queue import ExperimentRunQueue
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.service import EvaluationDatasetService
from packages.evaluation.statistics_service import EvaluationStatisticsService
from packages.model_gateway.contracts import PROVIDER_EGRESS_POLICY_VERSION
from packages.model_gateway.errors import ModelGatewayError
from packages.model_gateway.profile_resolution import ModelProfileResolver
from packages.model_gateway.repositories import SqlAlchemyModelGatewayRepository

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}/evaluation", tags=["evaluation"])
context_dependency = Depends(get_workspace_context)
db_session_dependency = Depends(get_db_session)
run_queue_dependency = Depends(get_experiment_run_queue)


async def _experiment_responses(session: AsyncSession, experiments: list):
    """Project the dataset identity from the immutable, workspace-scoped version."""
    bindings = {(row.workspace_id, row.dataset_version_id) for row in experiments}
    datasets = {}
    if bindings:
        rows = await session.execute(
            select(
                EvaluationDatasetVersion.workspace_id,
                EvaluationDatasetVersion.id,
                EvaluationDatasetVersion.dataset_id,
            ).where(
                tuple_(EvaluationDatasetVersion.workspace_id, EvaluationDatasetVersion.id).in_(
                    bindings
                )
            )
        )
        datasets = {(workspace, version): dataset for workspace, version, dataset in rows}
    responses = []
    for row in experiments:
        dataset_id = datasets.get((row.workspace_id, row.dataset_version_id))
        if dataset_id is None:
            raise AgentHubError(
                "EVALUATION_DATASET_VERSION_MISSING", "The frozen dataset version is missing.", 409
            )
        values = {
            field: getattr(row, field)
            for field in EvaluationExperimentResponse.model_fields
            if hasattr(row, field)
        }
        responses.append(
            EvaluationExperimentResponse.model_validate(values | {"dataset_id": dataset_id})
        )
    return responses


async def _variant_responses(
    session: AsyncSession,
    variants: list,
) -> list[EvaluationExperimentVariantResponse]:
    """Project variants with the owning agent filled in.

    The gate→publish bridge (and any deep link into an agent page) needs the
    agent id, which lives on the AgentVersion, not on the variant row.
    """

    version_ids = {item.agent_version_id for item in variants}
    agent_by_version: dict = {}
    if version_ids:
        rows = await session.execute(
            select(AgentVersion.id, AgentVersion.agent_id).where(AgentVersion.id.in_(version_ids))
        )
        agent_by_version = {version_id: agent_id for version_id, agent_id in rows}
    responses = []
    for item in variants:
        response = EvaluationExperimentVariantResponse.model_validate(item, from_attributes=True)
        agent_id = agent_by_version.get(item.agent_version_id)
        responses.append(response.model_copy(update={"agent_id": agent_id}))
    return responses


@router.post(
    "/datasets",
    response_model=EvaluationDatasetResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_dataset(
    workspace_id: UUID,
    payload: EvaluationDatasetCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationDatasetResponse:
    del workspace_id
    dataset = await EvaluationDatasetService().create_dataset(
        session,
        context=context,
        name=payload.name,
        description=payload.description,
    )
    return EvaluationDatasetResponse.model_validate(dataset, from_attributes=True)


@router.get("/datasets", response_model=EvaluationDatasetListResponse)
async def list_datasets(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> EvaluationDatasetListResponse:
    del workspace_id
    datasets, total = await EvaluationDatasetService().list_datasets(
        session, context=context, limit=limit, offset=offset
    )
    return EvaluationDatasetListResponse(
        items=[
            EvaluationDatasetResponse.model_validate(item, from_attributes=True)
            for item in datasets
        ],
        total=total,
    )


@router.get(
    "/datasets/{dataset_id}",
    response_model=EvaluationDatasetResponse,
)
async def get_dataset(
    workspace_id: UUID,
    dataset_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationDatasetResponse:
    del workspace_id
    dataset = await EvaluationDatasetService().get_dataset(
        session, context=context, dataset_id=dataset_id
    )
    return EvaluationDatasetResponse.model_validate(dataset, from_attributes=True)


@router.post(
    "/datasets/{dataset_id}/versions",
    response_model=EvaluationDatasetVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_dataset_version(
    workspace_id: UUID,
    dataset_id: UUID,
    payload: EvaluationDatasetVersionCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationDatasetVersionResponse:
    del workspace_id
    version = await EvaluationDatasetService().create_version(
        session,
        context=context,
        dataset_id=dataset_id,
        items=[item.model_dump() for item in payload.items],
        schema_version=payload.schema_version,
    )
    response = EvaluationDatasetVersionResponse.model_validate(version, from_attributes=True)
    return response.model_copy(update={"item_count": len(payload.items)})


@router.post(
    "/datasets/{dataset_id}/versions/from-run",
    response_model=EvaluationDatasetVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_dataset_version_from_run(
    workspace_id: UUID,
    dataset_id: UUID,
    payload: EvaluationDatasetVersionFromRunRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationDatasetVersionResponse:
    del workspace_id
    service = EvaluationDatasetService()
    version = await service.create_version_from_run(
        session,
        context=context,
        dataset_id=dataset_id,
        base_version_id=payload.base_version_id,
        run_id=payload.run_id,
        case_key=payload.case_key,
        split=payload.split,
        category=payload.category,
        expected=payload.expected,
        tags=payload.tags,
        cutoff_step_index=payload.cutoff_step_index,
        available_actions=payload.available_actions,
    )
    items = await service.list_version_items(
        session, context=context, dataset_id=dataset_id, version_id=version.id
    )
    response = EvaluationDatasetVersionResponse.model_validate(version, from_attributes=True)
    return response.model_copy(update={"item_count": len(items)})


@router.get(
    "/datasets/{dataset_id}/versions",
    response_model=list[EvaluationDatasetVersionResponse],
)
async def list_dataset_versions(
    workspace_id: UUID,
    dataset_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationDatasetVersionResponse]:
    del workspace_id
    versions = await EvaluationDatasetService().list_versions(
        session, context=context, dataset_id=dataset_id
    )
    return [
        EvaluationDatasetVersionResponse.model_validate(version, from_attributes=True)
        for version in versions
    ]


@router.get(
    "/datasets/{dataset_id}/versions/{version_id}",
    response_model=EvaluationDatasetVersionDetailResponse,
)
async def get_dataset_version(
    workspace_id: UUID,
    dataset_id: UUID,
    version_id: UUID,
    include_expected: bool = Query(default=False),
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationDatasetVersionDetailResponse:
    del workspace_id
    service = EvaluationDatasetService()
    version = await service.get_version(
        session, context=context, dataset_id=dataset_id, version_id=version_id
    )
    items = await service.list_version_items(
        session, context=context, dataset_id=dataset_id, version_id=version_id
    )
    # HOLDOUT expected answers are the release gate's secrets. They leave the
    # API only for callers holding evaluation_manage AND asking explicitly;
    # everyone else gets empty payloads. Evaluation runners consume the items
    # through the services directly, so redaction here never affects runs.
    redact_expected = not (include_expected and EVALUATION_MANAGE in context.permissions)
    projected_items = []
    for item in items:
        item_response = EvaluationDatasetItemResponse.model_validate(item, from_attributes=True)
        if redact_expected and item.split == "HOLDOUT":
            item_response = item_response.model_copy(update={"expected": {}})
        projected_items.append(item_response)
    response = EvaluationDatasetVersionResponse.model_validate(version, from_attributes=True)
    return EvaluationDatasetVersionDetailResponse(
        **response.model_dump(exclude={"item_count"}),
        item_count=len(items),
        items=projected_items,
    )


@router.post(
    "/datasets/{dataset_id}/versions/{version_id}/publish",
    response_model=EvaluationDatasetVersionResponse,
)
async def publish_dataset_version(
    workspace_id: UUID,
    dataset_id: UUID,
    version_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationDatasetVersionResponse:
    del workspace_id
    service = EvaluationDatasetService()
    version = await service.publish_version(
        session,
        context=context,
        dataset_id=dataset_id,
        version_id=version_id,
    )
    items = await service.list_version_items(
        session, context=context, dataset_id=dataset_id, version_id=version_id
    )
    response = EvaluationDatasetVersionResponse.model_validate(version, from_attributes=True)
    return response.model_copy(update={"item_count": len(items)})


@router.post(
    "/pricing-snapshots",
    response_model=PricingSnapshotResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_pricing_snapshot(
    workspace_id: UUID,
    payload: PricingSnapshotCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> PricingSnapshotResponse:
    del workspace_id
    snapshot = await EvaluationDatasetService().create_pricing_snapshot(
        session,
        context=context,
        name=payload.name,
        provider=payload.provider,
        model=payload.model,
        currency=payload.currency,
        input_price_per_1m=payload.input_price_per_1m,
        output_price_per_1m=payload.output_price_per_1m,
        cached_input_price_per_1m=payload.cached_input_price_per_1m,
        effective_at=payload.effective_at,
        source_note=payload.source_note,
    )
    return PricingSnapshotResponse.model_validate(snapshot, from_attributes=True)


@router.get("/pricing-snapshots", response_model=list[PricingSnapshotResponse])
async def list_pricing_snapshots(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[PricingSnapshotResponse]:
    del workspace_id
    snapshots = await EvaluationDatasetService().list_pricing_snapshots(session, context=context)
    return [
        PricingSnapshotResponse.model_validate(snapshot, from_attributes=True)
        for snapshot in snapshots
    ]


@router.get("/gateway-models", response_model=dict[str, Any])
async def list_evaluation_gateway_models(
    workspace_id: UUID,
    judge_profile_id: UUID | None = None,
    user_simulator_profile_id: UUID | None = None,
    failure_attributor_profile_id: UUID | None = None,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    del workspace_id
    repository = SqlAlchemyModelGatewayRepository(session)
    return await EvaluationModelConfigService(repository).resolve_role_models(
        context,
        overrides={
            "judge": judge_profile_id,
            "user_simulator": user_simulator_profile_id,
            "failure_attributor": failure_attributor_profile_id,
        },
    )


async def _freeze_judge_profile(
    session: AsyncSession,
    context: WorkspaceExecutionContext,
    model_profile_id: UUID | None,
) -> FrozenJudgeProfile | None:
    """Freeze the judge identity through the same path agent publication uses.

    The permission is re-checked here rather than left to the service, because the
    resolution happens first and an unauthorised caller must not learn from it
    whether a model profile exists.  It is the existing ``evaluation_manage``
    permission -- choosing a judge is part of defining an experiment, not a new
    capability.
    """

    if model_profile_id is None:
        return None
    if EVALUATION_MANAGE not in context.permissions:
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
    repository = SqlAlchemyModelGatewayRepository(session)
    try:
        chain = await ModelProfileResolver(repository).resolve_chain(context, model_profile_id)
    except ModelGatewayError:
        raise _judge_profile_unavailable() from None
    profile = chain[0]
    credential = await repository.get_provider_credential(context, profile.provider_credential_id)
    if credential is None or not credential.enabled:
        raise _judge_profile_unavailable()
    try:
        return freeze_judge_profile(
            profile,
            provider=credential.provider,
            provider_egress={
                "policy_version": PROVIDER_EGRESS_POLICY_VERSION,
                "base_url": credential.base_url,
            },
        )
    except (TypeError, ValueError):
        raise _judge_profile_unavailable() from None


def _judge_profile_unavailable() -> AgentHubError:
    return AgentHubError(
        "MODEL_PROFILE_DISABLED",
        "The judge model profile is unavailable.",
        422,
    )


@router.post(
    "/experiments",
    response_model=EvaluationExperimentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_experiment(
    workspace_id: UUID,
    payload: EvaluationExperimentCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationExperimentResponse:
    del workspace_id
    if payload.judge_model_profile_id and payload.judge_model_profile_ids:
        raise AgentHubError(
            "EVALUATION_EXPERIMENT_INVALID",
            "Choose either one judge profile or a judge ensemble, not both.",
            422,
        )
    judge_profile = None
    judge_ensemble = None
    if payload.judge_model_profile_ids:
        profiles = [
            await _freeze_judge_profile(session, context, profile_id)
            for profile_id in payload.judge_model_profile_ids
        ]
        if any(profile is None for profile in profiles):
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INVALID",
                "Every ensemble judge profile must resolve.",
                422,
            )
        try:
            judge_ensemble = FrozenJudgeEnsemble(tuple(profiles), strategy=payload.judge_strategy)
        except ValueError:
            raise AgentHubError(
                "EVALUATION_EXPERIMENT_INVALID",
                "The judge ensemble definition is invalid.",
                422,
            ) from None
    else:
        judge_profile = await _freeze_judge_profile(
            session, context, payload.judge_model_profile_id
        )
    experiment = await ExperimentService().create_experiment(
        session,
        context=context,
        name=payload.name,
        description=payload.description,
        dataset_version_id=payload.dataset_version_id,
        split=payload.split,
        purpose=payload.purpose,
        repetitions=payload.repetitions,
        evidence_level=payload.evidence_level,
        judge_profile=judge_profile,
        judge_ensemble=judge_ensemble,
        execution_policy_version_id=payload.execution_policy_version_id,
        profile_version_id=payload.profile_version_id,
        environment_profile_version_id=payload.environment_profile_version_id,
        budget_policy=payload.budget_policy,
    )
    return (await _experiment_responses(session, [experiment]))[0]


@router.get("/experiments", response_model=EvaluationExperimentListResponse)
async def list_experiments(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> EvaluationExperimentListResponse:
    del workspace_id
    experiments, total = await ExperimentService().list_experiments(
        session, context=context, limit=limit, offset=offset
    )
    return EvaluationExperimentListResponse(
        items=await _experiment_responses(session, experiments),
        total=total,
    )


@router.get(
    "/experiments/{experiment_id}",
    response_model=EvaluationExperimentDetailResponse,
)
async def get_experiment(
    workspace_id: UUID,
    experiment_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationExperimentDetailResponse:
    del workspace_id
    service = ExperimentService()
    experiment = await service.get_experiment(session, context=context, experiment_id=experiment_id)
    variants = await service.list_variants(session, context=context, experiment_id=experiment_id)
    count = await service.holdout_exposure_count(
        session, context=context, experiment_id=experiment_id
    )
    response = (await _experiment_responses(session, [experiment]))[0]
    return EvaluationExperimentDetailResponse(
        **response.model_dump(exclude={"holdout_exposure_count"}),
        holdout_exposure_count=count,
        variants=await _variant_responses(session, variants),
    )


@router.post(
    "/experiments/{experiment_id}/variants",
    response_model=EvaluationExperimentVariantResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_experiment_variant(
    workspace_id: UUID,
    experiment_id: UUID,
    payload: EvaluationExperimentVariantCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationExperimentVariantResponse:
    del workspace_id
    variant = await ExperimentService().add_variant(
        session,
        context=context,
        experiment_id=experiment_id,
        label=payload.label,
        agent_version_id=payload.agent_version_id,
        pricing_snapshot_id=payload.pricing_snapshot_id,
        ordinal=payload.ordinal,
        variant_metadata=payload.variant_metadata,
    )
    return (await _variant_responses(session, [variant]))[0]


@router.get(
    "/experiments/{experiment_id}/variants",
    response_model=list[EvaluationExperimentVariantResponse],
)
async def list_experiment_variants(
    workspace_id: UUID,
    experiment_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationExperimentVariantResponse]:
    del workspace_id
    variants = await ExperimentService().list_variants(
        session, context=context, experiment_id=experiment_id
    )
    return await _variant_responses(session, variants)


@router.post(
    "/experiments/{experiment_id}/finalize",
    response_model=EvaluationExperimentDetailResponse,
)
async def finalize_experiment(
    workspace_id: UUID,
    experiment_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationExperimentDetailResponse:
    del workspace_id
    service = ExperimentService()
    experiment = await service.finalize_experiment(
        session, context=context, experiment_id=experiment_id
    )
    variants = await service.list_variants(session, context=context, experiment_id=experiment_id)
    count = await service.holdout_exposure_count(
        session, context=context, experiment_id=experiment_id
    )
    response = (await _experiment_responses(session, [experiment]))[0]
    return EvaluationExperimentDetailResponse(
        **response.model_dump(exclude={"holdout_exposure_count"}),
        holdout_exposure_count=count,
        variants=await _variant_responses(session, variants),
    )


@router.post(
    "/experiments/{experiment_id}/runs",
    response_model=EvaluationExperimentRunResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_experiment_run(
    request: Request,
    workspace_id: UUID,
    experiment_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    queue: ExperimentRunQueue = run_queue_dependency,
) -> EvaluationExperimentRunResponse:
    del workspace_id
    run, exposure_index = await ExperimentService().create_run(
        session, context=context, experiment_id=experiment_id
    )
    try:
        await queue.enqueue(run.id)
    except Exception:
        request.app.state.evaluation_enqueue_failures = (
            getattr(request.app.state, "evaluation_enqueue_failures", 0) + 1
        )
    response = EvaluationExperimentRunResponse.model_validate(run, from_attributes=True)
    return response.model_copy(update={"holdout_exposure_index": exposure_index})


@router.get(
    "/experiment-runs/{run_id}",
    response_model=EvaluationExperimentRunResponse,
)
async def get_experiment_run(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationExperimentRunResponse:
    del workspace_id
    run, exposure_index = await ExperimentService().get_run(session, context=context, run_id=run_id)
    response = EvaluationExperimentRunResponse.model_validate(run, from_attributes=True)
    return response.model_copy(update={"holdout_exposure_index": exposure_index})


@router.get(
    "/experiments/{experiment_id}/runs",
    response_model=list[EvaluationExperimentRunResponse],
)
async def list_experiment_runs(
    workspace_id: UUID,
    experiment_id: UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationExperimentRunResponse]:
    del workspace_id
    runs = await ExperimentService().list_experiment_runs(
        session, context=context, experiment_id=experiment_id, limit=limit, offset=offset
    )
    return [
        EvaluationExperimentRunResponse.model_validate(run, from_attributes=True) for run in runs
    ]


@router.get(
    "/experiment-runs/{run_id}/case-results",
    response_model=EvaluationCaseResultListResponse,
)
async def list_experiment_run_case_results(
    workspace_id: UUID,
    run_id: UUID,
    status: str | None = Query(default=None, max_length=16),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationCaseResultListResponse:
    del workspace_id
    if status is not None and status not in {item.value for item in EvaluationCaseResultStatus}:
        raise AgentHubError(
            "EVALUATION_CASE_RESULT_STATUS_INVALID",
            "Unknown case result status filter.",
            422,
        )
    result = await ExperimentService().list_case_results(
        session, context=context, run_id=run_id, status=status, limit=limit, offset=offset
    )
    summaries = await EvaluationEvidenceViewService().summarize_case_results(
        session,
        context=context,
        run_id=run_id,
        cases=result["items"],
    )
    items = []
    for case in result["items"]:
        response = EvaluationCaseResultResponse.model_validate(case, from_attributes=True)
        summary = summaries.get(case.id)
        if summary is not None:
            task_success = summary.get("task_success")
            response = response.model_copy(
                update={
                    **summary,
                    "task_success": (
                        EvaluationEvidenceTaskSuccessResponse.model_validate(task_success)
                        if task_success is not None
                        else None
                    ),
                }
            )
        items.append(response)
    return EvaluationCaseResultListResponse(
        total=result["total"],
        items=items,
    )


@router.get(
    "/experiment-runs/{run_id}/case-results/{case_id}/evidence",
    response_model=EvaluationCaseEvidenceResponse,
)
async def get_experiment_case_evidence(
    workspace_id: UUID,
    run_id: UUID,
    case_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationCaseEvidenceResponse:
    del workspace_id
    evidence = await EvaluationEvidenceViewService().get_case_evidence(
        session,
        context=context,
        run_id=run_id,
        case_id=case_id,
    )
    return EvaluationCaseEvidenceResponse.model_validate(evidence)


@router.post(
    "/experiment-runs/{run_id}/cancel",
    response_model=EvaluationExperimentRunResponse,
)
async def cancel_experiment_run(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationExperimentRunResponse:
    del workspace_id
    run = await ExperimentService().request_run_cancel(session, context=context, run_id=run_id)
    return EvaluationExperimentRunResponse.model_validate(run, from_attributes=True)


@router.get(
    "/experiment-runs/{run_id}/progress",
    response_model=EvaluationExperimentRunProgressResponse,
)
async def get_experiment_run_progress(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationExperimentRunProgressResponse:
    del workspace_id
    progress = await ExperimentService().run_progress(session, context=context, run_id=run_id)
    return EvaluationExperimentRunProgressResponse.model_validate(progress)


@router.post("/experiment-runs/{run_id}/metrics", response_model=dict[str, Any])
async def materialize_experiment_run_metrics(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    del workspace_id
    return await EvaluationMetricsService().materialize_metrics(
        session, context=context, run_id=run_id
    )


@router.get("/experiment-runs/{run_id}/metrics", response_model=dict[str, Any])
async def get_experiment_run_metrics(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    del workspace_id
    return await EvaluationMetricsService().get_persisted_metrics(
        session, context=context, run_id=run_id
    )


@router.get("/experiment-runs/{run_id}/statistics", response_model=dict[str, Any])
async def get_experiment_run_statistics(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    """Reliability and uncertainty for a run: ``pass^k``, interval, variance, consistency.

    Read-only: it rebuilds trial outcomes from persisted case results, so calling it on a
    historical run never changes that run's stored metrics.
    """

    del workspace_id
    return await EvaluationStatisticsService().compute(session, context=context, run_id=run_id)


@router.get("/experiment-runs/{run_id}/failure-taxonomy", response_model=dict[str, Any])
async def get_experiment_run_failure_taxonomy(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    del workspace_id
    return await EvaluationStatisticsService().failure_taxonomy(
        session, context=context, run_id=run_id
    )


@router.get("/experiment-runs/{run_id}/evolution-proposals", response_model=dict[str, Any])
async def get_experiment_run_evolution_proposals(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    """Derive four-layer evolution proposals from a run's persisted failure taxonomy."""
    del workspace_id
    taxonomy = await EvaluationStatisticsService().failure_taxonomy(
        session, context=context, run_id=run_id
    )
    records: list[FailureAttributionRecord] = []
    for item in taxonomy.get("cases", []):
        case_key = str(item.get("case_key") or item.get("case_id") or "")
        labels = item.get("labels") or []
        passed = item.get("task_success") is True and not labels
        if passed:
            records.append(
                FailureAttributionRecord(
                    case_key=case_key,
                    passed=True,
                    source="NONE",
                    error_category=None,
                    first_error_step_index=None,
                    target_layer=None,
                )
            )
            continue
        code = str(labels[0].get("code")) if labels else "SILENT_FAILURE"
        step_idx = labels[0].get("step_index") if labels else None
        outcome = TrajectoryOutcome(
            case_id=case_key,
            passed=False,
            failure_category=code,
            tool_error_code=code if "TOOL" in code or "BUDGET" in code else None,
        )
        records.append(
            FailureAttributionRecord(
                case_key=case_key,
                passed=False,
                source="RULE",
                error_category=code,
                first_error_step_index=step_idx if isinstance(step_idx, int) else None,
                target_layer=attribute_failure_layer(outcome),
                direct_error=str(labels[0].get("description") or code) if labels else code,
            )
        )
    return build_evolution_report(records)


@router.post(
    "/experiment-runs/{run_id}/comparisons",
    response_model=EvaluationComparisonResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_experiment_comparison(
    workspace_id: UUID,
    run_id: UUID,
    payload: EvaluationComparisonCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationComparisonResponse:
    del workspace_id
    comparison = await EvaluationMetricsService().create_comparison(
        session,
        context=context,
        run_id=run_id,
        baseline_variant_id=payload.baseline_variant_id,
        candidate_variant_id=payload.candidate_variant_id,
    )
    return EvaluationComparisonResponse.model_validate(comparison, from_attributes=True)


@router.get(
    "/experiment-runs/{run_id}/comparisons",
    response_model=list[EvaluationComparisonResponse],
)
async def list_experiment_comparisons(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationComparisonResponse]:
    del workspace_id
    comparisons = await EvaluationMetricsService().get_comparisons(
        session, context=context, run_id=run_id
    )
    return [
        EvaluationComparisonResponse.model_validate(item, from_attributes=True)
        for item in comparisons
    ]


@router.get(
    "/experiment-runs/{run_id}/comparisons/{comparison_id}",
    response_model=EvaluationComparisonResponse,
)
async def get_experiment_comparison(
    workspace_id: UUID,
    run_id: UUID,
    comparison_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationComparisonResponse:
    del workspace_id
    comparison = await EvaluationMetricsService().get_comparison(
        session,
        context=context,
        run_id=run_id,
        comparison_id=comparison_id,
    )
    return EvaluationComparisonResponse.model_validate(comparison, from_attributes=True)


@router.get(
    "/experiment-runs/{run_id}/comparisons/{comparison_id}/paired-success",
    response_model=PairedSuccessResponse,
)
async def get_comparison_paired_success(
    workspace_id: UUID,
    run_id: UUID,
    comparison_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    del workspace_id
    comparison = await EvaluationMetricsService().get_comparison(
        session, context=context, run_id=run_id, comparison_id=comparison_id
    )
    return await EvaluationStatisticsService().paired_comparison(
        session,
        context=context,
        run_id=run_id,
        baseline_variant_id=comparison.baseline_variant_id,
        candidate_variant_id=comparison.candidate_variant_id,
    )


@router.post(
    "/experiment-runs/{run_id}/comparisons/{comparison_id}/ablation",
    response_model=EvaluationAblationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_experiment_ablation(
    workspace_id: UUID,
    run_id: UUID,
    comparison_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationAblationResponse:
    del workspace_id
    result = await EvaluationAblationService().create_ablation(
        session, context=context, run_id=run_id, comparison_id=comparison_id
    )
    return EvaluationAblationResponse.model_validate(result, from_attributes=True)


@router.get(
    "/experiment-runs/{run_id}/comparisons/{comparison_id}/ablation",
    response_model=EvaluationAblationResponse,
)
async def get_experiment_ablation(
    workspace_id: UUID,
    run_id: UUID,
    comparison_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationAblationResponse:
    del workspace_id
    result = await EvaluationAblationService().get_ablation(
        session, context=context, run_id=run_id, comparison_id=comparison_id
    )
    return EvaluationAblationResponse.model_validate(result, from_attributes=True)


@router.post(
    "/release-gate-policies",
    response_model=EvaluationReleaseGatePolicyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_release_gate_policy(
    workspace_id: UUID,
    payload: EvaluationReleaseGatePolicyCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationReleaseGatePolicyResponse:
    del workspace_id
    policy = await EvaluationReleaseGateService().create_policy(
        session,
        context=context,
        name=payload.name,
        description=payload.description,
        policy_json=payload.policy_json,
    )
    return EvaluationReleaseGatePolicyResponse.model_validate(policy, from_attributes=True)


@router.get(
    "/release-gate-policies",
    response_model=list[EvaluationReleaseGatePolicyResponse],
)
async def list_release_gate_policies(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationReleaseGatePolicyResponse]:
    del workspace_id
    policies = await EvaluationReleaseGateService().list_policies(session, context=context)
    return [
        EvaluationReleaseGatePolicyResponse.model_validate(policy, from_attributes=True)
        for policy in policies
    ]


@router.get(
    "/release-gate-policies/{policy_id}",
    response_model=EvaluationReleaseGatePolicyResponse,
)
async def get_release_gate_policy(
    workspace_id: UUID,
    policy_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationReleaseGatePolicyResponse:
    del workspace_id
    policy = await EvaluationReleaseGateService().get_policy(
        session, context=context, policy_id=policy_id
    )
    return EvaluationReleaseGatePolicyResponse.model_validate(policy, from_attributes=True)


@router.post(
    "/experiment-runs/{run_id}/comparisons/{comparison_id}/release-gates",
    response_model=EvaluationReleaseGateDecisionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_release_gate_decision(
    workspace_id: UUID,
    run_id: UUID,
    comparison_id: UUID,
    payload: EvaluationReleaseGateCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationReleaseGateDecisionResponse:
    del workspace_id
    decision = await EvaluationReleaseGateService().create_decision(
        session,
        context=context,
        run_id=run_id,
        comparison_id=comparison_id,
        policy_id=payload.policy_id,
    )
    return EvaluationReleaseGateDecisionResponse.model_validate(decision, from_attributes=True)


@router.get(
    "/experiment-runs/{run_id}/comparisons/{comparison_id}/release-gates",
    response_model=list[EvaluationReleaseGateDecisionResponse],
)
async def list_release_gate_decisions(
    workspace_id: UUID,
    run_id: UUID,
    comparison_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationReleaseGateDecisionResponse]:
    del workspace_id
    decisions = await EvaluationReleaseGateService().list_decisions(
        session, context=context, run_id=run_id, comparison_id=comparison_id
    )
    return [
        EvaluationReleaseGateDecisionResponse.model_validate(decision, from_attributes=True)
        for decision in decisions
    ]


@router.get(
    "/experiment-runs/{run_id}/comparisons/{comparison_id}/release-gates/{policy_id}",
    response_model=EvaluationReleaseGateDecisionResponse,
)
async def get_release_gate_decision(
    workspace_id: UUID,
    run_id: UUID,
    comparison_id: UUID,
    policy_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationReleaseGateDecisionResponse:
    del workspace_id
    decision = await EvaluationReleaseGateService().get_decision(
        session,
        context=context,
        run_id=run_id,
        comparison_id=comparison_id,
        policy_id=policy_id,
    )
    return EvaluationReleaseGateDecisionResponse.model_validate(decision, from_attributes=True)


__all__ = ["router"]

# --- V2-1h execution-policy management API (D01) --------------------------------
from datetime import datetime as _datetime  # noqa: E402

from pydantic import BaseModel  # noqa: E402

from packages.evaluation.policy import EvaluationPolicyService  # noqa: E402
from packages.evaluation.policy.models import (  # noqa: E402
    EvaluationExecutionPolicyVersion,
)


class EvaluationPolicyVersionCreateRequest(BaseModel):
    name: str | None = None
    mode: str = "READ_ONLY"
    tool_rules: dict[str, Any] = {}
    allowed_resource_scopes: list[Any] = []
    allowed_connection_ids: list[Any] = []
    effect_allowlist: list[Any] = []
    network_policy_ref: str | None = None
    environment_profile_ref: str | None = None
    limits: dict[str, Any] = {}


class EvaluationPolicyVersionResponse(BaseModel):
    id: UUID
    policy_id: UUID
    revision: int
    mode: str
    status: str
    policy_hash: str
    published_at: _datetime | None = None


def _require_policy_manage(context: WorkspaceExecutionContext) -> None:
    if EVALUATION_MANAGE not in context.permissions:
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)


@router.post(
    "/execution-policies",
    response_model=EvaluationPolicyVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_execution_policy(
    workspace_id: UUID,
    payload: EvaluationPolicyVersionCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationPolicyVersionResponse:
    _require_policy_manage(context)
    version = await EvaluationPolicyService(session).create_draft(
        workspace_id=workspace_id,
        created_by=UUID(str(context.user_id)),
        name=payload.name or "policy",
        mode=payload.mode,
        tool_rules=payload.tool_rules,
        allowed_resource_scopes=payload.allowed_resource_scopes,
        allowed_connection_ids=payload.allowed_connection_ids,
        effect_allowlist=payload.effect_allowlist,
        network_policy_ref=payload.network_policy_ref,
        environment_profile_ref=payload.environment_profile_ref,
        limits=payload.limits,
    )
    await session.commit()
    return EvaluationPolicyVersionResponse.model_validate(version, from_attributes=True)


@router.post(
    "/execution-policies/{policy_id}/versions",
    response_model=EvaluationPolicyVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_execution_policy_revision(
    workspace_id: UUID,
    policy_id: UUID,
    payload: EvaluationPolicyVersionCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationPolicyVersionResponse:
    _require_policy_manage(context)
    version = await EvaluationPolicyService(session).create_draft(
        workspace_id=workspace_id,
        created_by=UUID(str(context.user_id)),
        policy_id=policy_id,
        mode=payload.mode,
        tool_rules=payload.tool_rules,
        allowed_resource_scopes=payload.allowed_resource_scopes,
        allowed_connection_ids=payload.allowed_connection_ids,
        effect_allowlist=payload.effect_allowlist,
        network_policy_ref=payload.network_policy_ref,
        environment_profile_ref=payload.environment_profile_ref,
        limits=payload.limits,
    )
    await session.commit()
    return EvaluationPolicyVersionResponse.model_validate(version, from_attributes=True)


@router.post(
    "/execution-policies/versions/{version_id}/publish",
    response_model=EvaluationPolicyVersionResponse,
)
async def publish_execution_policy(
    workspace_id: UUID,
    version_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationPolicyVersionResponse:
    _require_policy_manage(context)
    version = await EvaluationPolicyService(session).publish(
        workspace_id=workspace_id, version_id=version_id
    )
    await session.commit()
    return EvaluationPolicyVersionResponse.model_validate(version, from_attributes=True)


@router.post("/execution-policies/versions/{version_id}/revoke")
async def revoke_execution_policy(
    workspace_id: UUID,
    version_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    await EvaluationPolicyService(session).revoke(
        workspace_id=workspace_id,
        version_id=version_id,
        revoked_by=UUID(str(context.user_id)),
    )
    await session.commit()
    return {"revoked": True}


@router.get("/execution-policies", response_model=list[EvaluationPolicyVersionResponse])
async def list_execution_policies(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationPolicyVersionResponse]:
    _require_evidence_read(context)
    rows = list(
        await session.scalars(
            select(EvaluationExecutionPolicyVersion)
            .where(EvaluationExecutionPolicyVersion.workspace_id == workspace_id)
            .order_by(
                EvaluationExecutionPolicyVersion.policy_id,
                EvaluationExecutionPolicyVersion.revision,
            )
        )
    )
    return [
        EvaluationPolicyVersionResponse.model_validate(row, from_attributes=True) for row in rows
    ]


# --- V2-2h read-only evidence / assessment API (D02) ---------------------------
from packages.control_plane.rbac import EVALUATION_READ  # noqa: E402
from packages.evaluation.evidence.models import (  # noqa: E402
    EvaluationEvidenceAssessment,
    EvaluationEvidenceRecord,
)


class EvaluationEvidenceRecordResponse(BaseModel):
    id: UUID
    kind: str
    source_service: str
    source_revision: str | None = None
    trust_domain: str
    payload_hash: str
    status: str
    recorded_at: _datetime


class EvaluationEvidenceAssessmentResponse(BaseModel):
    id: UUID
    revision: int
    verifier_version: str
    verified_level: str
    dimensions: dict[str, Any]
    coverage: dict[str, Any]
    missing_reason: str | None = None
    conflict_reason: str | None = None
    facts_hash: str
    assessment_hash: str
    created_at: _datetime


def _require_evidence_read(context: WorkspaceExecutionContext) -> None:
    if (
        EVALUATION_READ not in context.permissions
        and EVALUATION_MANAGE not in context.permissions
        and "workspace_read" not in context.permissions
    ):
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)


@router.get(
    "/experiment-runs/{run_id}/evidence",
    response_model=list[EvaluationEvidenceRecordResponse],
)
async def list_experiment_run_evidence(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationEvidenceRecordResponse]:
    _require_evidence_read(context)
    rows = list(
        await session.scalars(
            select(EvaluationEvidenceRecord)
            .where(
                EvaluationEvidenceRecord.workspace_id == workspace_id,
                EvaluationEvidenceRecord.experiment_run_id == run_id,
            )
            .order_by(EvaluationEvidenceRecord.recorded_at)
        )
    )
    return [
        EvaluationEvidenceRecordResponse.model_validate(row, from_attributes=True) for row in rows
    ]


@router.get(
    "/experiment-runs/{run_id}/evidence-assessments",
    response_model=list[EvaluationEvidenceAssessmentResponse],
)
async def list_experiment_run_evidence_assessments(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationEvidenceAssessmentResponse]:
    _require_evidence_read(context)
    rows = list(
        await session.scalars(
            select(EvaluationEvidenceAssessment)
            .where(
                EvaluationEvidenceAssessment.workspace_id == workspace_id,
                EvaluationEvidenceAssessment.experiment_run_id == run_id,
            )
            .order_by(EvaluationEvidenceAssessment.revision.desc())
        )
    )
    return [
        EvaluationEvidenceAssessmentResponse.model_validate(row, from_attributes=True)
        for row in rows
    ]


# --- V2-3j EvaluationProfile management API (D03) ------------------------------
from packages.evaluation.scoring import (  # noqa: E402
    PROFILE_TEMPLATES,
    EvaluationProfileService,
)
from packages.evaluation.scoring.models import (  # noqa: E402
    EvaluationProfileVersion,
)


class EvaluationProfileVersionCreateRequest(BaseModel):
    name: str | None = None
    domain: str | None = None
    task_kind: str | None = None
    config: dict[str, Any]
    evidence_requirements: dict[str, Any] = {}


class EvaluationProfileVersionResponse(BaseModel):
    id: UUID
    profile_id: UUID
    revision: int
    status: str
    profile_hash: str
    published_at: _datetime | None = None


@router.get("/profile-templates")
async def list_profile_templates(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
) -> dict[str, Any]:
    _require_evidence_read(context)
    del workspace_id
    return {"templates": sorted(PROFILE_TEMPLATES)}


@router.post(
    "/profiles",
    response_model=EvaluationProfileVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_profile(
    workspace_id: UUID,
    payload: EvaluationProfileVersionCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationProfileVersionResponse:
    _require_policy_manage(context)
    version = await EvaluationProfileService(session).create_draft(
        workspace_id=workspace_id,
        created_by=UUID(str(context.user_id)),
        name=payload.name or "profile",
        domain=payload.domain,
        task_kind=payload.task_kind,
        config=payload.config,
        evidence_requirements=payload.evidence_requirements,
    )
    await session.commit()
    return EvaluationProfileVersionResponse.model_validate(version, from_attributes=True)


@router.post(
    "/profiles/{profile_id}/versions",
    response_model=EvaluationProfileVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_profile_revision(
    workspace_id: UUID,
    profile_id: UUID,
    payload: EvaluationProfileVersionCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationProfileVersionResponse:
    _require_policy_manage(context)
    version = await EvaluationProfileService(session).create_draft(
        workspace_id=workspace_id,
        created_by=UUID(str(context.user_id)),
        profile_id=profile_id,
        config=payload.config,
        evidence_requirements=payload.evidence_requirements,
    )
    await session.commit()
    return EvaluationProfileVersionResponse.model_validate(version, from_attributes=True)


@router.post(
    "/profiles/versions/{version_id}/publish",
    response_model=EvaluationProfileVersionResponse,
)
async def publish_profile(
    workspace_id: UUID,
    version_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationProfileVersionResponse:
    _require_policy_manage(context)
    version = await EvaluationProfileService(session).publish(
        workspace_id=workspace_id, version_id=version_id
    )
    await session.commit()
    return EvaluationProfileVersionResponse.model_validate(version, from_attributes=True)


@router.get("/profiles", response_model=list[EvaluationProfileVersionResponse])
async def list_profiles(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationProfileVersionResponse]:
    _require_evidence_read(context)
    rows = list(
        await session.scalars(
            select(EvaluationProfileVersion)
            .where(EvaluationProfileVersion.workspace_id == workspace_id)
            .order_by(EvaluationProfileVersion.profile_id, EvaluationProfileVersion.revision)
        )
    )
    return [
        EvaluationProfileVersionResponse.model_validate(row, from_attributes=True) for row in rows
    ]


# --- V2-6e read-only evaluation platform endpoints ---------------------------
from packages.evaluation.calibration.models import JudgeCalibrationRun  # noqa: E402
from packages.evaluation.env_registry import EvaluationEnvironmentProfile  # noqa: E402
from packages.evaluation.history.models import EvaluationScoringRun  # noqa: E402
from packages.evaluation.online.models import EvaluationOnlinePolicy  # noqa: E402


@router.get("/calibration-runs")
async def list_calibration_runs(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[dict[str, Any]]:
    _require_evidence_read(context)
    rows = list(
        await session.scalars(
            select(JudgeCalibrationRun)
            .where(JudgeCalibrationRun.workspace_id == workspace_id)
            .order_by(JudgeCalibrationRun.created_at)
        )
    )
    return [
        {
            "id": str(row.id),
            "rubric_version_id": str(row.rubric_version_id),
            "status": row.status,
            "report_hash": row.report_hash,
        }
        for row in rows
    ]


@router.get("/online-policies")
async def list_online_policies(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[dict[str, Any]]:
    _require_evidence_read(context)
    rows = list(
        await session.scalars(
            select(EvaluationOnlinePolicy)
            .where(EvaluationOnlinePolicy.workspace_id == workspace_id)
            .order_by(EvaluationOnlinePolicy.created_at)
        )
    )
    return [
        {
            "id": str(row.id),
            "name": row.name,
            "sample_rate_bps": row.sample_rate_bps,
            "status": row.status,
        }
        for row in rows
    ]


@router.get("/environment-profiles")
async def list_environment_profiles(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[dict[str, Any]]:
    _require_evidence_read(context)
    rows = list(
        await session.scalars(
            select(EvaluationEnvironmentProfile)
            .where(EvaluationEnvironmentProfile.workspace_id == workspace_id)
            .order_by(EvaluationEnvironmentProfile.created_at)
        )
    )
    return [
        {
            "id": str(row.id),
            "name": row.name,
            "kind": row.kind,
            "version": row.version,
            "status": row.status,
        }
        for row in rows
    ]


@router.get("/scoring-runs/{source_run_id}")
async def list_scoring_runs(
    workspace_id: UUID,
    source_run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[dict[str, Any]]:
    _require_evidence_read(context)
    rows = list(
        await session.scalars(
            select(EvaluationScoringRun)
            .where(
                EvaluationScoringRun.workspace_id == workspace_id,
                EvaluationScoringRun.source_experiment_run_id == source_run_id,
            )
            .order_by(EvaluationScoringRun.revision)
        )
    )
    return [
        {
            "id": str(row.id),
            "revision": row.revision,
            "state": row.state,
            "method_version": row.method_version,
            "supersedes_scoring_run_id": str(row.supersedes_scoring_run_id)
            if row.supersedes_scoring_run_id
            else None,
        }
        for row in rows
    ]


# --- V2.0.2 write endpoints: rescore, regate, online-policies, environment-profiles ---
class ScoringRunCreateRequest(BaseModel):
    method_version: str = "profile-v1"
    profile_version_id: UUID | None = None
    execute: bool = True


class RegateRequest(BaseModel):
    policy_id: UUID
    supersedes_decision_id: UUID
    evidence_assessment_id: UUID | None = None
    evidence_assessment_hash: str | None = None
    scoring_run_id: UUID | None = None
    method_version: str = "release_gate_v2"


class OnlinePolicyCreateRequest(BaseModel):
    name: str
    sample_rate_bps: int = 1000
    salt: str = "default-salt"
    scorers: dict[str, Any] = {}
    status: str = "DRAFT"


class EnvironmentProfileCreateRequest(BaseModel):
    name: str
    kind: str = "SANDBOX"
    version: str = "v1"
    capability_manifest: dict[str, Any] = {}
    resource_scope: dict[str, Any] = {}


@router.post(
    "/experiment-runs/{run_id}/scoring-runs",
    status_code=status.HTTP_201_CREATED,
)
async def create_and_optionally_execute_scoring_run(
    workspace_id: UUID,
    run_id: UUID,
    payload: ScoringRunCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    from packages.core.canonical.json_hash import canonical_json_hash
    from packages.evaluation.history.service import ScoringRunService

    evidence_rows = list(
        await session.scalars(
            select(EvaluationEvidenceRecord).where(
                EvaluationEvidenceRecord.workspace_id == workspace_id,
                EvaluationEvidenceRecord.experiment_run_id == run_id,
            )
        )
    )
    evidence_snapshot_hash = (
        canonical_json_hash(
            sorted(
                (
                    {"id": str(r.id), "kind": r.kind, "payload_hash": r.payload_hash}
                    for r in evidence_rows
                ),
                key=lambda entry: entry["id"],
            )
        )
        if evidence_rows
        else None
    )
    profile_hash = ""
    if payload.profile_version_id is not None:
        profile_version = await session.scalar(
            select(EvaluationProfileVersion).where(
                EvaluationProfileVersion.workspace_id == workspace_id,
                EvaluationProfileVersion.id == payload.profile_version_id,
            )
        )
        if profile_version is None:
            raise AgentHubError(
                "EVALUATION_PROFILE_VERSION_NOT_FOUND",
                "The evaluation profile version was not found.",
                404,
            )
        profile_hash = profile_version.profile_hash
    svc = ScoringRunService(session)
    scoring_run = await svc.create_rescore(
        workspace_id=workspace_id,
        source_experiment_run_id=run_id,
        method_version=payload.method_version,
        created_by=UUID(str(context.user_id)),
        evidence_snapshot_hash=evidence_snapshot_hash,
        profile_version_id=payload.profile_version_id,
        profile_hash=profile_hash,
    )
    if payload.execute:
        scoring_run = await svc.execute_rescore(
            workspace_id=workspace_id, scoring_run_id=scoring_run.id
        )
    await session.commit()
    return {
        "id": str(scoring_run.id),
        "revision": scoring_run.revision,
        "state": scoring_run.state,
        "method_version": scoring_run.method_version,
        "metrics_snapshot": scoring_run.metrics_snapshot,
        "supersedes_scoring_run_id": str(scoring_run.supersedes_scoring_run_id)
        if scoring_run.supersedes_scoring_run_id
        else None,
    }


@router.post("/scoring-runs/{scoring_run_id}/execute")
async def execute_scoring_run(
    workspace_id: UUID,
    scoring_run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    from packages.evaluation.history.service import ScoringRunService

    scoring_run = await ScoringRunService(session).execute_rescore(
        workspace_id=workspace_id, scoring_run_id=scoring_run_id
    )
    await session.commit()
    return {
        "id": str(scoring_run.id),
        "revision": scoring_run.revision,
        "state": scoring_run.state,
        "method_version": scoring_run.method_version,
        "metrics_snapshot": scoring_run.metrics_snapshot,
    }


@router.post(
    "/experiment-runs/{run_id}/comparisons/{comparison_id}/release-gates/regate",
    response_model=EvaluationReleaseGateDecisionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def regate_release_gate_decision(
    workspace_id: UUID,
    run_id: UUID,
    comparison_id: UUID,
    payload: RegateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationReleaseGateDecisionResponse:
    del workspace_id
    decision = await EvaluationReleaseGateService().regate(
        session,
        context=context,
        run_id=run_id,
        comparison_id=comparison_id,
        policy_id=payload.policy_id,
        supersedes_decision_id=payload.supersedes_decision_id,
        evidence_assessment_id=payload.evidence_assessment_id,
        evidence_assessment_hash=payload.evidence_assessment_hash,
        scoring_run_id=payload.scoring_run_id,
        method_version=payload.method_version,
    )
    return EvaluationReleaseGateDecisionResponse.model_validate(decision, from_attributes=True)


@router.post("/online-policies", status_code=status.HTTP_201_CREATED)
async def create_online_policy(
    workspace_id: UUID,
    payload: OnlinePolicyCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    from packages.evaluation.online.service import OnlineEvaluationService

    policy = await OnlineEvaluationService(session).create_policy(
        workspace_id=workspace_id,
        created_by=UUID(str(context.user_id)),
        name=payload.name,
        sample_rate_bps=payload.sample_rate_bps,
        salt=payload.salt,
        scorers=payload.scorers,
        status=payload.status,
    )
    await session.commit()
    return {
        "id": str(policy.id),
        "name": policy.name,
        "sample_rate_bps": policy.sample_rate_bps,
        "status": policy.status,
    }


@router.post("/online-policies/{policy_id}/publish")
async def publish_online_policy(
    workspace_id: UUID,
    policy_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    policy = await session.scalar(
        select(EvaluationOnlinePolicy).where(
            EvaluationOnlinePolicy.workspace_id == workspace_id,
            EvaluationOnlinePolicy.id == policy_id,
        )
    )
    if policy is None:
        raise AgentHubError("ONLINE_POLICY_NOT_FOUND", "The online policy was not found.", 404)
    policy.status = "PUBLISHED"
    await session.commit()
    return {
        "id": str(policy.id),
        "name": policy.name,
        "sample_rate_bps": policy.sample_rate_bps,
        "status": policy.status,
    }


@router.post("/environment-profiles", status_code=status.HTTP_201_CREATED)
async def create_environment_profile(
    workspace_id: UUID,
    payload: EnvironmentProfileCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    from packages.evaluation.env_registry import EnvironmentRegistryService

    profile = await EnvironmentRegistryService(session).register(
        workspace_id=workspace_id,
        created_by=UUID(str(context.user_id)),
        name=payload.name,
        kind=payload.kind,
        version=payload.version,
        capability_manifest=payload.capability_manifest,
        resource_scope=payload.resource_scope,
    )
    await session.commit()
    return {
        "id": str(profile.id),
        "name": profile.name,
        "kind": profile.kind,
        "version": profile.version,
        "status": profile.status,
    }


@router.post("/environment-profiles/{profile_id}/publish")
async def publish_environment_profile(
    workspace_id: UUID,
    profile_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    from packages.evaluation.env_registry import EnvironmentRegistryService

    profile = await EnvironmentRegistryService(session).publish(
        workspace_id=workspace_id, profile_id=profile_id
    )
    await session.commit()
    return {
        "id": str(profile.id),
        "name": profile.name,
        "kind": profile.kind,
        "version": profile.version,
        "status": profile.status,
    }
