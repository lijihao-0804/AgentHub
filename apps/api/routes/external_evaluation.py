"""External-result endpoints. This transport never receives prompts, answers or audio."""

from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.dependencies import get_db_session
from apps.api.knowledge_dependencies import get_workspace_context
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation import external

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}/evaluation", tags=["evaluation"])
context_dependency = Depends(get_workspace_context)
db_session_dependency = Depends(get_db_session)


class Finish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_hash: external.Digest


@router.post("/experiments/{experiment_id}/external-runs")
async def start_external(
    workspace_id: UUID,
    experiment_id: UUID,
    body: external.ExternalPlan,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
):
    return await external.register(session, context, experiment_id, body)


@router.post("/experiment-runs/{run_id}/external-results")
async def deliver_external(
    workspace_id: UUID,
    run_id: UUID,
    body: external.Delivery,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
):
    return await external.deliver(session, context, run_id, body)


@router.post("/experiment-runs/{run_id}/external-results/finish")
async def finish_external(
    workspace_id: UUID,
    run_id: UUID,
    body: Finish,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
):
    return await external.finish(session, context, run_id, body.plan_hash)


@router.post("/experiment-runs/{run_id}/external-results/reviews")
async def review_external(
    workspace_id: UUID,
    run_id: UUID,
    body: external.ReviewBatch,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
):
    return await external.review(session, context, run_id, body)


@router.get("/experiment-runs/{run_id}/external-results")
async def read_external(
    workspace_id: UUID,
    run_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
):
    return await external.report(session, context, run_id)
