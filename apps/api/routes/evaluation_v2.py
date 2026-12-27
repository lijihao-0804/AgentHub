"""Evaluation V2 governance, evidence, scoring profile, rescore, regate and platform routes."""

from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from datetime import datetime as _datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, ConfigDict, StrictInt
from pydantic import Field as _Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.dependencies import get_db_session
from apps.api.evaluation_assistant import router as intent_router
from apps.api.knowledge_dependencies import get_agent_run_workspace_context
from apps.api.online_coverage import coverage_summary
from apps.api.schemas.evaluation import EvaluationReleaseGateDecisionResponse
from apps.api.schemas.feedback import FeedbackResponse
from packages.control_plane.rbac import EVALUATION_MANAGE, EVALUATION_READ
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.calibration.models import JudgeCalibrationRun
from packages.evaluation.calibration.reviews import METHOD as BLIND_METHOD
from packages.evaluation.env_registry import EvaluationEnvironmentProfile
from packages.evaluation.evidence.models import (
    EvaluationEvidenceAssessment,
    EvaluationEvidenceRecord,
)
from packages.evaluation.gateway_report import gateway_report
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.models import EvaluationExperimentRun
from packages.evaluation.online.models import EvaluationOnlinePolicy
from packages.evaluation.policy import EvaluationPolicyService
from packages.evaluation.policy.models import EvaluationExecutionPolicyVersion
from packages.evaluation.release_gate import (
    RELEASE_GATE_METHOD_VERSION,
    EvaluationReleaseGateService,
)
from packages.evaluation.scoring import PROFILE_TEMPLATES, EvaluationProfileService
from packages.evaluation.scoring.catalog import RECIPES, resolve_recipe
from packages.evaluation.scoring.dispatch import dispatch, get_run, progress
from packages.evaluation.scoring.models import EvaluationProfile, EvaluationProfileVersion
from packages.evaluation.scoring.preflight import preview_profile
from packages.feedback.online_inbox import list_inbox
from packages.feedback.service import FeedbackService

v2_router = APIRouter(
    prefix="/api/v1/workspaces/{workspace_id}/evaluation",
    tags=["evaluation"],
)
v2_router.include_router(intent_router)
v2_router.get("/online-coverage")(coverage_summary)
context_dependency = Depends(get_agent_run_workspace_context)
db_session_dependency = Depends(get_db_session)


# --- V2-1h execution-policy management API (D01) --------------------------------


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


def _actor_id(context: WorkspaceExecutionContext) -> UUID:
    try:
        return UUID(str(context.user_id))
    except (TypeError, ValueError):
        raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401) from None


@asynccontextmanager
async def _configuration_write(session: AsyncSession):
    # A competing creator can win either during service.flush() or at commit.
    try:
        yield
    except IntegrityError as exc:
        await session.rollback()
        if (getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)) != "23505":
            raise
        raise AgentHubError(
            "EVALUATION_CONFIGURATION_CONFLICT", "The name or revision is already in use.", 409
        ) from None


class GatewayStreamMetrics(BaseModel):
    content_n: int | None
    p50_ms: float | None
    p95_ms: float | None
    stream_n: int | None = None
    reasoning_n: int | None = None
    reasoning_to_content_n: int | None = None
    reasoning_to_content_p50_ms: float | None = None
    reasoning_to_content_p95_ms: float | None = None
    connection_n: int | None = None
    connection_reused_n: int | None = None
    connection_wait_n: int | None = None
    connection_wait_p50_ms: float | None = None
    connection_wait_p95_ms: float | None = None
    tokens_per_second: float | None
    graded: int | None
    correct: int | None


class GatewayModeMetrics(GatewayStreamMetrics):
    mode: Literal["off", "low", "high", "default", "unknown"]


class GatewayComparisonRow(GatewayStreamMetrics):
    run_id: UUID
    variant_id: UUID
    model: str | None
    adapter: Literal["native", "litellm", "mixed"] | None
    mode: Literal["default", "off", "low", "high", "auto", "mixed"] | None
    signature: str | None
    parity: Literal["match", "mismatch", "unknown"]
    cases: int | None
    failures: int | None
    timeouts: int | None
    truncated: int | None
    protocol_errors: int | None
    by_mode: list[GatewayModeMetrics] = _Field(default_factory=list)
    cache_ratio: Annotated[float, _Field(ge=0, le=1)] | None
    cost_per_case: Decimal | None
    currency: Annotated[str, _Field(pattern="^[A-Z]{3}$")] | None
    cache_savings: Decimal | None
    tool_cases: int | None
    tool_args_ok: int | None
    tool_success: int | None


class GatewayComparisonResponse(BaseModel):
    rows: list[GatewayComparisonRow]
    production_signature: str | None


@v2_router.get("/gateway-comparison", response_model=GatewayComparisonResponse)
async def get_gateway_comparison(
    request: Request,
    workspace_id: UUID,
    run_id: Annotated[list[UUID], Query(min_length=1, max_length=4)],
    production_version_id: UUID | None = None,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> GatewayComparisonResponse:
    if EVALUATION_READ not in context.permissions:
        _require_policy_manage(context)
    if UUID(context.workspace_id) != workspace_id:
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
    if (
        set(request.query_params) - {"run_id", "production_version_id"}
        or len(request.query_params.getlist("production_version_id")) > 1
        or len(set(run_id)) != len(run_id)
    ):
        raise AgentHubError("VALIDATION_ERROR", "Invalid comparison parameters.", 422)
    report = await gateway_report(
        session,
        workspace_id=workspace_id,
        run_ids=run_id,
        production_version_id=production_version_id,
    )
    return GatewayComparisonResponse.model_validate(report)


@v2_router.post(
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
    async with _configuration_write(session):
        version = await EvaluationPolicyService(session).create_draft(
            workspace_id=workspace_id,
            created_by=_actor_id(context),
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


@v2_router.post(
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
    async with _configuration_write(session):
        version = await EvaluationPolicyService(session).create_draft(
            workspace_id=workspace_id,
            created_by=_actor_id(context),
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


@v2_router.post(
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


@v2_router.post("/execution-policies/versions/{version_id}/revoke")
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
        revoked_by=_actor_id(context),
    )
    await session.commit()
    return {"revoked": True}


@v2_router.get("/execution-policies", response_model=list[EvaluationPolicyVersionResponse])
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


def _native_parent(model, source_id):
    # Historical projections cannot turn an external receipt into native evidence.
    return (
        select(EvaluationExperimentRun.id)
        .where(
            EvaluationExperimentRun.workspace_id == model.workspace_id,
            EvaluationExperimentRun.id == source_id,
            EvaluationExperimentRun.external_execution.is_(None),
            EvaluationExperimentRun.external_request_id.is_(None),
        )
        .exists()
    )


@v2_router.get(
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
                _native_parent(
                    EvaluationEvidenceRecord, EvaluationEvidenceRecord.experiment_run_id
                ),
            )
            .order_by(EvaluationEvidenceRecord.recorded_at)
        )
    )
    return [
        EvaluationEvidenceRecordResponse.model_validate(row, from_attributes=True) for row in rows
    ]


@v2_router.get(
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
                _native_parent(
                    EvaluationEvidenceAssessment, EvaluationEvidenceAssessment.experiment_run_id
                ),
            )
            .order_by(EvaluationEvidenceAssessment.revision.desc())
        )
    )
    return [
        EvaluationEvidenceAssessmentResponse.model_validate(row, from_attributes=True)
        for row in rows
    ]


# --- V2-3j EvaluationProfile management API (D03) ------------------------------


class EvaluationProfileVersionCreateRequest(BaseModel):
    name: str | None = None
    domain: str | None = None
    task_kind: str | None = None
    config: dict[str, Any]
    evidence_requirements: dict[str, Any] = {}


class EvaluationProfileVersionResponse(BaseModel):
    name: str | None = None
    task_kind: str | None = None
    id: UUID
    profile_id: UUID
    revision: int
    status: str
    profile_hash: str
    published_at: _datetime | None = None


class RecipeDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = _Field(min_length=1, max_length=200)
    key: str = _Field(min_length=1, max_length=64)
    revision: str = _Field(pattern="^[0-9a-f]{64}$")


class PreflightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_version_id: UUID
    split: Literal["DEV", "HOLDOUT"]
    profile_version_id: UUID | None = None
    interactive_version: (
        Literal[
            "v1", "v2", "interactive-v2", "interactive-v2.1", "interactive-v2.2", "interactive-v3"
        ]
        | None
    ) = None


@v2_router.get("/profile-catalog")
async def list_recipes(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
) -> list[dict[str, Any]]:
    _require_evidence_read(context)
    return [recipe.describe() for recipe in RECIPES]


@v2_router.post("/profile-preflight")
async def profile_preflight(
    workspace_id: UUID,
    payload: PreflightRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    return await preview_profile(session, workspace_id, **payload.model_dump())


@v2_router.post("/profiles/from-template", status_code=status.HTTP_201_CREATED)
async def create_from_template(
    workspace_id: UUID,
    payload: RecipeDraft,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> EvaluationProfileVersionResponse:
    _require_policy_manage(context)
    recipe = resolve_recipe(payload.key, payload.revision)
    try:
        version = await EvaluationProfileService(session).create_draft(
            workspace_id=workspace_id,
            created_by=_actor_id(context),
            name=payload.name,
            task_kind=recipe.category,
            config=recipe.config(),
        )
        response = EvaluationProfileVersionResponse.model_validate(version, from_attributes=True)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise AgentHubError(
            "EVALUATION_PROFILE_CREATE_CONFLICT", "Check the profile name and retry.", 409
        ) from exc
    return response.model_copy(update={"name": payload.name, "task_kind": recipe.category})


@v2_router.get("/profile-templates")
async def list_profile_templates(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
) -> dict[str, Any]:
    _require_evidence_read(context)
    del workspace_id
    return {"templates": sorted(PROFILE_TEMPLATES)}


@v2_router.post(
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
    async with _configuration_write(session):
        version = await EvaluationProfileService(session).create_draft(
            workspace_id=workspace_id,
            created_by=_actor_id(context),
            name=payload.name or "profile",
            domain=payload.domain,
            task_kind=payload.task_kind,
            config=payload.config,
            evidence_requirements=payload.evidence_requirements,
        )
        await session.commit()
    return EvaluationProfileVersionResponse.model_validate(version, from_attributes=True)


@v2_router.post(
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
    async with _configuration_write(session):
        version = await EvaluationProfileService(session).create_draft(
            workspace_id=workspace_id,
            created_by=_actor_id(context),
            profile_id=profile_id,
            config=payload.config,
            evidence_requirements=payload.evidence_requirements,
        )
        await session.commit()
    return EvaluationProfileVersionResponse.model_validate(version, from_attributes=True)


@v2_router.post(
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


@v2_router.get("/profiles", response_model=list[EvaluationProfileVersionResponse])
async def list_profiles(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[EvaluationProfileVersionResponse]:
    _require_evidence_read(context)
    rows = await session.execute(
        select(EvaluationProfileVersion, EvaluationProfile.name, EvaluationProfile.task_kind)
        .join(
            EvaluationProfile,
            (EvaluationProfile.workspace_id == EvaluationProfileVersion.workspace_id)
            & (EvaluationProfile.id == EvaluationProfileVersion.profile_id),
        )
        .where(EvaluationProfileVersion.workspace_id == workspace_id)
        .order_by(EvaluationProfile.name, EvaluationProfileVersion.revision.desc())
    )
    return [
        EvaluationProfileVersionResponse.model_validate(row, from_attributes=True).model_copy(
            update={"name": name, "task_kind": kind}
        )
        for row, name, kind in rows
    ]


# --- V2-6e read-only evaluation platform endpoints ---------------------------


@v2_router.get("/calibration-runs")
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
            # The packet endpoint determines the actor's stage, including WAIT.
            **(
                {
                    "blind_packet_available": (
                        row.status == "LABELING"
                        and row.method_version == BLIND_METHOD
                        and bool(row.review_set)
                    )
                }
                if EVALUATION_MANAGE in context.permissions
                else {}
            ),
        }
        for row in rows
    ]


class InboxFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: Annotated[StrictInt, _Field(ge=-1, le=1)]
    category: Literal["FACTUAL", "RETRIEVAL", "TOOL", "LATENCY", "EXPRESSION", "OTHER"]
    comment: str = _Field(default="", max_length=4000)
    corrected_answer: str | None = _Field(default=None, max_length=16000)


@v2_router.get("/online-inbox")
async def online_inbox(
    workspace_id: UUID,
    group: Literal["risk", "ordinary", "all"] = "risk",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
):
    return await list_inbox(session, context, workspace_id, group=group, limit=limit, offset=offset)


@v2_router.post("/online-inbox/{sample_id}/feedback", response_model=FeedbackResponse)
async def submit_inbox_feedback(
    workspace_id: UUID,
    sample_id: UUID,
    payload: InboxFeedback,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
):
    return await FeedbackService().from_sample(
        session, context, workspace_id, sample_id, **payload.model_dump()
    )


@v2_router.get("/online-policies")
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


@v2_router.get("/environment-profiles")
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


@v2_router.get("/scoring-runs/{source_run_id}")
async def list_scoring_runs(
    workspace_id: UUID,
    source_run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> list[dict[str, Any]]:
    if EVALUATION_READ not in context.permissions:
        _require_policy_manage(context)
    rows = list(
        await session.scalars(
            select(EvaluationScoringRun)
            .where(
                EvaluationScoringRun.workspace_id == workspace_id,
                EvaluationScoringRun.source_experiment_run_id == source_run_id,
                _native_parent(EvaluationScoringRun, EvaluationScoringRun.source_experiment_run_id),
            )
            .order_by(EvaluationScoringRun.revision)
        )
    )
    return [
        {
            "id": str(row.id),
            "revision": row.revision,
            "state": row.state,
            "progress": progress(row),
            "method_version": row.method_version,
            "profile_version_id": str(row.profile_version_id) if row.profile_version_id else None,
            "profile_hash": row.profile_hash,
            "evidence_snapshot_hash": row.evidence_snapshot_hash,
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
    method_version: str = RELEASE_GATE_METHOD_VERSION


class OnlinePolicyCreateRequest(BaseModel):
    name: str
    sample_rate_bps: int = _Field(default=1000, ge=0, le=10000)
    salt: str = _Field(default_factory=lambda: secrets.token_hex(16), min_length=1, max_length=64)
    scorers: dict[str, Any] = {}
    status: Literal["DRAFT", "PUBLISHED"] = "DRAFT"


class EnvironmentProfileCreateRequest(BaseModel):
    name: str
    kind: str = "SANDBOX"
    version: str = "v1"
    capability_manifest: dict[str, Any] = {}
    resource_scope: dict[str, Any] = {}


def _scoring_broker(request: Request):
    broker = getattr(request.app.state, "scoring_broker", None)
    if broker is None:
        from apps.worker.celery_app import create_celery_app

        broker = create_celery_app(request.app.state.settings)
        request.app.state.scoring_broker = broker
    return broker


@v2_router.post(
    "/experiment-runs/{run_id}/scoring-runs",
    status_code=status.HTTP_201_CREATED,
)
async def create_and_optionally_execute_scoring_run(
    request: Request,
    workspace_id: UUID,
    run_id: UUID,
    payload: ScoringRunCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    actor_id = _actor_id(context)
    from packages.core.canonical.json_hash import canonical_json_hash
    from packages.evaluation.history.service import ScoringRunService

    evidence_rows = list(
        await session.execute(
            select(
                EvaluationEvidenceRecord.id,
                EvaluationEvidenceRecord.kind,
                EvaluationEvidenceRecord.payload_hash,
            ).where(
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
        created_by=actor_id,
        evidence_snapshot_hash=evidence_snapshot_hash,
        profile_version_id=payload.profile_version_id,
        profile_hash=profile_hash,
    )
    if payload.execute:
        scoring_run = await dispatch(
            session, workspace_id, scoring_run.id, _scoring_broker(request)
        )
    else:
        await session.commit()
    return {
        "id": str(scoring_run.id),
        "progress": progress(scoring_run),
        "revision": scoring_run.revision,
        "state": scoring_run.state,
        "method_version": scoring_run.method_version,
        "profile_version_id": str(scoring_run.profile_version_id)
        if scoring_run.profile_version_id
        else None,
        "profile_hash": scoring_run.profile_hash,
        "evidence_snapshot_hash": scoring_run.evidence_snapshot_hash,
        "metrics_snapshot": scoring_run.metrics_snapshot if scoring_run.state != "PENDING" else {},
        "supersedes_scoring_run_id": str(scoring_run.supersedes_scoring_run_id)
        if scoring_run.supersedes_scoring_run_id
        else None,
    }


@v2_router.get("/scoring-runs/{scoring_run_id}/status")
async def scoring_run_status(
    workspace_id: UUID,
    scoring_run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    if EVALUATION_READ not in context.permissions:
        _require_policy_manage(context)
    return _scoring_result(await get_run(session, workspace_id, scoring_run_id))


@v2_router.post("/scoring-runs/{scoring_run_id}/execute", status_code=202)
async def execute_scoring_run(
    request: Request,
    workspace_id: UUID,
    scoring_run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    scoring_run = await dispatch(session, workspace_id, scoring_run_id, _scoring_broker(request))
    return _scoring_result(scoring_run)


def _scoring_result(scoring_run: EvaluationScoringRun) -> dict[str, Any]:
    return {
        "id": str(scoring_run.id),
        "progress": progress(scoring_run),
        "revision": scoring_run.revision,
        "state": scoring_run.state,
        "method_version": scoring_run.method_version,
        "profile_version_id": str(scoring_run.profile_version_id)
        if scoring_run.profile_version_id
        else None,
        "profile_hash": scoring_run.profile_hash,
        "evidence_snapshot_hash": scoring_run.evidence_snapshot_hash,
        "metrics_snapshot": scoring_run.metrics_snapshot if scoring_run.state != "PENDING" else {},
    }


@v2_router.post(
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


@v2_router.post("/online-policies", status_code=status.HTTP_201_CREATED)
async def create_online_policy(
    workspace_id: UUID,
    payload: OnlinePolicyCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    from packages.evaluation.online.service import OnlineEvaluationService

    async with _configuration_write(session):
        policy = await OnlineEvaluationService(session).create_policy(
            workspace_id=workspace_id,
            created_by=_actor_id(context),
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


@v2_router.post("/online-policies/{policy_id}/publish")
async def publish_online_policy(
    workspace_id: UUID,
    policy_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    from packages.evaluation.online.service import OnlineEvaluationService

    policy = await OnlineEvaluationService(session).publish_policy(
        workspace_id=workspace_id, policy_id=policy_id
    )
    await session.commit()
    return {
        "id": str(policy.id),
        "name": policy.name,
        "sample_rate_bps": policy.sample_rate_bps,
        "status": policy.status,
    }


@v2_router.post("/environment-profiles", status_code=status.HTTP_201_CREATED)
async def create_environment_profile(
    workspace_id: UUID,
    payload: EnvironmentProfileCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
) -> dict[str, Any]:
    _require_policy_manage(context)
    from packages.evaluation.env_registry import EnvironmentRegistryService

    async with _configuration_write(session):
        profile = await EnvironmentRegistryService(session).register(
            workspace_id=workspace_id,
            created_by=_actor_id(context),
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


@v2_router.post("/environment-profiles/{profile_id}/publish")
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
