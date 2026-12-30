from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.agent_runtime_dependencies import get_production_agent_run_service
from apps.api.auth_dependencies import get_current_principal
from apps.api.dependencies import get_db_session, get_db_session_factory
from apps.api.knowledge_dependencies import get_workspace_context
from apps.api.schemas.approvals import (
    ApprovalBatchRequest,
    ApprovalBatchResponse,
    ApprovalDecisionResponse,
    ApprovalDenyRequest,
    ApprovalInboxResponse,
    ApprovalListResponse,
    ApprovalPreferencesRequest,
    ApprovalPreferencesResponse,
    ApprovalReceiptResponse,
    ApprovalReconcileRequest,
)
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import ApprovalDecisionStatus, ApprovalExecutionStatus, ApprovalService
from packages.approvals.delegation import read_preferences, write_preferences
from packages.control_plane.rbac import APPROVE_ACTION, WORKSPACE_READ
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.approval_adapter import ApprovalEvidence

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}", tags=["approvals"])
context_dependency = Depends(get_workspace_context)
session_dependency = Depends(get_db_session)


async def _decision_context(workspace_id: UUID, request: Request) -> WorkspaceExecutionContext:
    # An approver need not have agent_run. Close both authentication and
    # membership reads before the runtime starts doing work.
    async with get_db_session_factory(request)() as session:
        principal = await get_current_principal(request, session=session)
        context = await get_workspace_context(workspace_id, principal=principal, session=session)
        if (
            not principal.user_id
            or context.user_id != principal.user_id
            or context.workspace_id != str(workspace_id)
            or not {WORKSPACE_READ, APPROVE_ACTION} <= context.permissions
        ):
            raise AgentHubError("FORBIDDEN", "Approval access is required.", 403)
        return context


decision_dependency = Depends(_decision_context)


@router.get("/approval-preferences/me", response_model=ApprovalPreferencesResponse)
async def get_approval_preferences(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = session_dependency,
) -> ApprovalPreferencesResponse:
    del workspace_id
    return ApprovalPreferencesResponse.model_validate(await read_preferences(session, context))


@router.put("/approval-preferences/me", response_model=ApprovalPreferencesResponse)
async def set_approval_preferences(
    workspace_id: UUID,
    payload: ApprovalPreferencesRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = session_dependency,
) -> ApprovalPreferencesResponse:
    del workspace_id
    return ApprovalPreferencesResponse.model_validate(
        await write_preferences(
            session, context, level=payload.level, max_auto_denials=payload.max_auto_denials
        )
    )


def _approval_service(request: Request) -> ApprovalService:
    factory = getattr(request.app.state, "db_session_factory", None)
    if factory is None:
        raise AgentHubError("DATABASE_NOT_CONFIGURED", "Database access is not configured.", 503)
    return ApprovalService(
        factory, settings=request.app.state.settings, approval_evidence=ApprovalEvidence()
    )


def _agent_run_service(request: Request) -> AgentRunService:
    return get_production_agent_run_service(request)


@router.get("/approvals", response_model=ApprovalListResponse)
async def list_approvals(
    workspace_id: UUID,
    request: Request,
    decision: Literal["PENDING", "DECIDED"] | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    context: WorkspaceExecutionContext = context_dependency,
) -> ApprovalListResponse:
    del workspace_id
    items, total = await _approval_service(request).list_page(context, decision, limit, offset)
    return ApprovalListResponse(
        items=[ApprovalInboxResponse.for_reader(approval, context) for approval in items],
        total=total,
    )


@router.post("/approvals/batch", response_model=ApprovalBatchResponse)
async def decide_approvals(
    workspace_id: UUID,
    payload: ApprovalBatchRequest,
    request: Request,
    context: WorkspaceExecutionContext = decision_dependency,
) -> ApprovalBatchResponse:
    approvals = _approval_service(request)
    rows, active, run_status = await approvals.decide_batch(
        context,
        payload.approval_ids,
        decision=ApprovalDecisionStatus(payload.decision),
        reason=payload.reason,
    )
    run_id = rows[0].run_id
    if active is not None:
        settings = getattr(getattr(request, "app", None), "state", None)
        app_settings = getattr(settings, "settings", None)
        if getattr(app_settings, "run_execution_in_worker", False):
            import asyncio

            from apps.worker.tasks.agent_runs import resume_agent_run

            await asyncio.to_thread(resume_agent_run.delay, str(run_id), str(active))
        else:
            result = await _agent_run_service(request).resume(
                context, run_id=run_id, approval_id=active
            )
            run_status = result.status
        refreshed = {row.id: row for row in await approvals.list_for_run(context, run_id)}
        rows = [refreshed[row.id] for row in rows]
    # Authenticate the HTTP response separately from the already-committed
    # decision. Losing access never causes a second vote or another resume.
    if isinstance(request, Request):
        current = await _decision_context(workspace_id, request)
        if (
            current.user_id != context.user_id
            or current.workspace_id != context.workspace_id
            or current.organization.organization_id != context.organization.organization_id
        ):
            raise AgentHubError("FORBIDDEN", "Approval access changed.", 403)
        context = current.model_copy(
            update={"permissions": context.permissions & current.permissions}
        )
    return ApprovalBatchResponse(
        items=[ApprovalInboxResponse.for_reader(row, context) for row in rows],
        run_id=run_id,
        run_status=run_status,
    )


@router.get("/approvals/{approval_id}", response_model=ApprovalInboxResponse)
async def get_approval(
    workspace_id: UUID,
    approval_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> ApprovalInboxResponse:
    del workspace_id
    approval = await _approval_service(request).get(context, approval_id)
    return ApprovalInboxResponse.for_reader(approval, context)


@router.post(
    "/approvals/{approval_id}/approve",
    response_model=ApprovalDecisionResponse,
    status_code=status.HTTP_200_OK,
)
async def approve_approval(
    workspace_id: UUID,
    approval_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = decision_dependency,
) -> ApprovalDecisionResponse:
    result = await decide_approvals(
        workspace_id,
        ApprovalBatchRequest(approval_ids=[approval_id], decision="APPROVED", reason=None),
        request,
        context,
    )
    return ApprovalDecisionResponse(
        approval=result.items[0],
        run_id=result.run_id,
        run_status=result.run_status,
    )


@router.post(
    "/approvals/{approval_id}/deny",
    response_model=ApprovalDecisionResponse,
    status_code=status.HTTP_200_OK,
)
async def deny_approval(
    workspace_id: UUID,
    approval_id: UUID,
    request: Request,
    payload: ApprovalDenyRequest | None = None,
    context: WorkspaceExecutionContext = decision_dependency,
) -> ApprovalDecisionResponse:
    result = await decide_approvals(
        workspace_id,
        ApprovalBatchRequest(
            approval_ids=[approval_id],
            decision="DENIED",
            reason=payload.reason if payload is not None else None,
        ),
        request,
        context,
    )
    return ApprovalDecisionResponse(
        approval=result.items[0],
        run_id=result.run_id,
        run_status=result.run_status,
    )


@router.post(
    "/approvals/{approval_id}/reconcile",
    response_model=ApprovalDecisionResponse,
    status_code=status.HTTP_200_OK,
)
async def reconcile_approval(
    workspace_id: UUID,
    approval_id: UUID,
    payload: ApprovalReconcileRequest,
    request: Request,
    session: AsyncSession = session_dependency,
    context: WorkspaceExecutionContext = context_dependency,
) -> ApprovalDecisionResponse:
    """Record a connector-verified conclusion or an explicit human declaration."""
    del workspace_id
    approval = await _approval_service(request).reconcile(
        context,
        approval_id,
        conclusion=ApprovalExecutionStatus(payload.conclusion),
        receipt=payload.receipt,
        note=payload.note,
        manual=payload.manual,
        receipt_connector=getattr(request.app.state, "receipt_connector", None),
    )
    run_status = await session.scalar(
        select(AgentRun.status).where(
            AgentRun.workspace_id == approval.workspace_id,
            AgentRun.id == approval.run_id,
        )
    )
    return ApprovalDecisionResponse(
        approval=ApprovalInboxResponse.for_reader(approval, context),
        run_id=approval.run_id,
        run_status=run_status,
    )


@router.get(
    "/approvals/{approval_id}/external-receipt",
    response_model=ApprovalReceiptResponse,
)
async def get_approval_external_receipt(
    workspace_id: UUID,
    approval_id: UUID,
    request: Request,
    context: WorkspaceExecutionContext = context_dependency,
) -> ApprovalReceiptResponse:
    """Read-only lookup of the external receipt for an approval.

    Never changes approval/run state and never re-dispatches the write; it only
    surfaces what the external system reports for this logical action.
    """
    del workspace_id
    evidence = await _approval_service(request).query_external_receipt(
        context,
        approval_id,
        receipt_connector=getattr(request.app.state, "receipt_connector", None),
    )
    return ApprovalReceiptResponse(
        logical_action_id=evidence.logical_action_id,
        idempotency_key=evidence.idempotency_key,
        found=evidence.found,
        external_status=evidence.external_status,
        receipt=evidence.receipt,
        source=evidence.source,
        retrieved_at=evidence.retrieved_at,
        verified_conclusion=evidence.verified_conclusion,
    )


__all__ = ["router"]
