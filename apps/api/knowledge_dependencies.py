from __future__ import annotations

from collections.abc import AsyncIterator
from functools import partial
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth_dependencies import get_current_principal
from apps.api.dependencies import get_db_session, get_db_session_factory
from apps.api.schemas.citation_qa import CitationQaRequest
from packages.agent_runtime.queue import AgentRunQueue, CeleryAgentRunQueue
from packages.control_plane.services import TenantService
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext, WorkspaceExecutionContext
from packages.core.http.quota import ModelLimits, QuotaError, RedisWorkspaceAdmission, workspace
from packages.evaluation.queue import CeleryExperimentRunQueue, ExperimentRunQueue
from packages.knowledge.adapters.celery_queue import CeleryIngestionQueue
from packages.knowledge.composition import (
    RetrievalComponents,
    production_retrieval_components,
)
from packages.knowledge.queue import IngestionQueue
from packages.model_gateway.contracts import ModelGateway, ResolvedModelGenerator
from packages.model_gateway.credentials import ProviderCredentialCipher
from packages.model_gateway.gateway import SessionScopedModelGenerator, SqlAlchemyModelGateway
from packages.model_gateway.quota import WorkspaceQuotas
from packages.observability import ProductionTraceSink

db_session_dependency = Depends(get_db_session)
principal_dependency = Depends(get_current_principal)


async def get_workspace_context(
    workspace_id: UUID,
    principal: PrincipalContext = principal_dependency,
    session: AsyncSession = db_session_dependency,
) -> WorkspaceExecutionContext:
    return (
        await TenantService().get_workspace_access(
            session, principal=principal, workspace_id=workspace_id
        )
    ).context


async def get_ingestion_queue(request: Request) -> IngestionQueue:
    queue = getattr(request.app.state, "ingestion_queue", None)
    if queue is None:
        from apps.worker.celery_app import create_celery_app

        queue = CeleryIngestionQueue(create_celery_app(request.app.state.settings))
        request.app.state.ingestion_queue = queue
    return queue


async def get_experiment_run_queue(request: Request) -> ExperimentRunQueue:
    queue = getattr(request.app.state, "experiment_run_queue", None)
    if queue is None:
        from apps.worker.celery_app import create_celery_app

        queue = CeleryExperimentRunQueue(create_celery_app(request.app.state.settings))
        request.app.state.experiment_run_queue = queue
    return queue


async def get_agent_run_queue(request: Request) -> AgentRunQueue:
    queue = getattr(request.app.state, "agent_run_queue", None)
    if queue is None:
        from apps.worker.celery_app import create_celery_app

        queue = CeleryAgentRunQueue(create_celery_app(request.app.state.settings))
        request.app.state.agent_run_queue = queue
    return queue


async def get_retrieval_components(request: Request) -> RetrievalComponents:
    """Use real adapters in production; tests override this dependency explicitly."""

    return production_retrieval_components(request.app.state.settings)


async def get_query_workspace_context(
    payload: CitationQaRequest,
    request: Request,
) -> WorkspaceExecutionContext:
    return await get_agent_run_workspace_context(payload.workspace_id, request)


async def get_agent_run_workspace_context(
    workspace_id: UUID,
    request: Request,
) -> WorkspaceExecutionContext:
    """Resolve run authorization before the long-lived run/stream begins.

    The returned context contains no live SQLAlchemy session.  This keeps the
    request-scoped authorization read short-lived, including for SSE streams.
    """

    async def resolve() -> WorkspaceExecutionContext:
        # Never carry a cached membership, identity map or open transaction across a yield.
        factory = get_db_session_factory(request)
        async with factory() as session:
            principal = await get_current_principal(request, session=session)
            return (
                await TenantService().get_workspace_access(
                    session, principal=principal, workspace_id=workspace_id
                )
            ).context

    original = await resolve()

    async def still_authorized() -> bool:
        current = await resolve()
        return (
            original.user_id is not None
            and current.user_id == original.user_id
            and current.workspace_id == original.workspace_id
            and current.organization.organization_id == original.organization.organization_id
            and "agent_run" in current.permissions
            and original.permissions <= current.permissions
        )

    request.state.check_run_delivery = still_authorized
    return original


def _model_quota(request: Request):
    quota = getattr(request.app.state, "workspace_model_quota", None)
    if getattr(request.app.state.settings, "workspace_quotas", None) is not None and not isinstance(
        quota, WorkspaceQuotas
    ):
        raise QuotaError()
    return quota


def _gateway_options(request: Request):
    quota = _model_quota(request)
    return {"workspace_quota": quota} if quota is not None else {}


async def admit_workspace_run(
    request: Request,
    workspace_id: UUID,
    context: Annotated[WorkspaceExecutionContext, Depends(get_agent_run_workspace_context)],
) -> AsyncIterator[WorkspaceExecutionContext]:
    """Request scope includes StreamingResponse completion and disconnect."""
    admission = getattr(request.app.state, "workspace_run_admission", None)
    if isinstance(admission, WorkspaceQuotas):
        if workspace(context) != workspace_id or admission is not _model_quota(request):
            raise QuotaError("WORKSPACE_SCOPE_INVALID")
        admission.runs(context)
        # QuotaRunService holds capacity for the producer, never its follower.
        yield context
        return
    if admission is None:
        yield context
        return
    if workspace(context) != workspace_id:
        raise QuotaError("WORKSPACE_SCOPE_INVALID")
    if not isinstance(admission, RedisWorkspaceAdmission) or isinstance(
        admission.limits, ModelLimits
    ):
        raise QuotaError()
    if "agent_run" not in context.permissions:
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
    async with admission.admit(context):
        yield context


async def get_model_gateway(
    request: Request,
    session: AsyncSession = db_session_dependency,
) -> ModelGateway:
    return SqlAlchemyModelGateway(
        session,
        credential_cipher=ProviderCredentialCipher.from_settings(request.app.state.settings),
        trace_sink=ProductionTraceSink(),
        **_gateway_options(request),
    )


async def get_citation_qa_model_plan_resolver(payload: CitationQaRequest):
    """Return the production resolver for the requested output capability."""
    from packages.knowledge.citation_qa import _resolve_model_plan

    return partial(_resolve_model_plan, output_mode=payload.output_mode)


async def get_citation_qa_generator(request: Request) -> ResolvedModelGenerator:
    cipher = ProviderCredentialCipher.from_settings(request.app.state.settings)
    return SessionScopedModelGenerator(
        get_db_session_factory(request),
        lambda session: SqlAlchemyModelGateway(
            session,
            credential_cipher=cipher,
            trace_sink=ProductionTraceSink(),
            **_gateway_options(request),
        ),
    )
