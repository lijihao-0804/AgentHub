"""Workspace-scoped HTTP surface for remote MCP connections.

These live on their own prefix rather than under ``/tools``. A connection is
not a tool and does not become one in 3A: it is a server AgentHub may talk to,
and the catalog it returns is something a human still has to promote.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.dependencies import get_db_session
from apps.api.knowledge_dependencies import get_workspace_context
from apps.api.schemas.mcp_connections import (
    McpConnectionCreateRequest,
    McpConnectionDiscoveryResponse,
    McpConnectionPatchRequest,
    McpConnectionResponse,
    McpConnectionRotateSecretRequest,
    McpConnectionTestResponse,
    McpSyncedTool,
    McpSyncRequest,
    McpToolDiff,
    McpToolImportRequest,
)
from apps.api.schemas.product_control_plane import ToolResponse
from packages.control_plane.product_control_plane import tool_projection
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.mcp.service import McpConnectionService

router = APIRouter(tags=["mcp-connections"])
db_session_dependency = Depends(get_db_session)
context_dependency = Depends(get_workspace_context)


def _connection_service(request: Request) -> McpConnectionService:
    return McpConnectionService(settings=request.app.state.settings)


service_dependency = Depends(_connection_service)

PREFIX = "/api/v1/workspaces/{workspace_id}/mcp-connections"


@router.get(PREFIX, response_model=list[McpConnectionResponse])
async def list_mcp_connections(
    workspace_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> list[McpConnectionResponse]:
    del workspace_id
    return [
        McpConnectionResponse.model_validate(item)
        for item in await service.list_connections(session, context)
    ]


@router.post(PREFIX, response_model=McpConnectionResponse, status_code=status.HTTP_201_CREATED)
async def create_mcp_connection(
    workspace_id: UUID,
    payload: McpConnectionCreateRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> McpConnectionResponse:
    del workspace_id
    item = await service.create_connection(
        session,
        context,
        name=payload.name,
        endpoint_url=payload.endpoint_url,
        auth_type=payload.auth_type,
        auth_header=payload.auth_header,
        context_policy=payload.context_policy,
        secret=payload.secret,
        enabled=payload.enabled,
        write_strategy=payload.write_strategy,
    )
    return McpConnectionResponse.model_validate(item)


@router.get(PREFIX + "/{connection_id}", response_model=McpConnectionResponse)
async def get_mcp_connection(
    workspace_id: UUID,
    connection_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> McpConnectionResponse:
    del workspace_id
    return McpConnectionResponse.model_validate(
        await service.get_connection(session, context, connection_id)
    )


@router.patch(PREFIX + "/{connection_id}", response_model=McpConnectionResponse)
async def patch_mcp_connection(
    workspace_id: UUID,
    connection_id: UUID,
    payload: McpConnectionPatchRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> McpConnectionResponse:
    del workspace_id
    item = await service.patch_connection(
        session, context, connection_id, payload.model_dump(exclude_unset=True)
    )
    return McpConnectionResponse.model_validate(item)


@router.post(PREFIX + "/{connection_id}/rotate-secret", response_model=McpConnectionResponse)
async def rotate_mcp_connection_secret(
    workspace_id: UUID,
    connection_id: UUID,
    payload: McpConnectionRotateSecretRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> McpConnectionResponse:
    del workspace_id
    item = await service.rotate_secret(session, context, connection_id, payload.secret)
    return McpConnectionResponse.model_validate(item)


@router.post(PREFIX + "/{connection_id}/test", response_model=McpConnectionTestResponse)
async def test_mcp_connection(
    workspace_id: UUID,
    connection_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> McpConnectionTestResponse:
    """Report whether the remote is reachable and speaks MCP.

    A remote that is down, slow, or rejecting the token is an answer about the
    remote, not an error in this request: those come back 200 with a status of
    ``unavailable`` and a normalized failure code. Authorization, validation
    and lifecycle problems remain ordinary 4xx.
    """

    del workspace_id
    return McpConnectionTestResponse.model_validate(
        await service.test_connection(session, context, connection_id)
    )


@router.post(
    PREFIX + "/{connection_id}/discover-tools",
    response_model=McpConnectionDiscoveryResponse,
)
async def discover_mcp_connection_tools(
    workspace_id: UUID,
    connection_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> McpConnectionDiscoveryResponse:
    """Read the remote tool catalog. Nothing is imported and nothing persisted."""

    del workspace_id
    return McpConnectionDiscoveryResponse.model_validate(
        await service.discover_tools(session, context, connection_id)
    )


@router.post(
    PREFIX + "/{connection_id}/import-tool",
    response_model=ToolResponse,
    status_code=status.HTTP_201_CREATED,
)
async def import_mcp_tool(
    workspace_id: UUID,
    connection_id: UUID,
    payload: McpToolImportRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> ToolResponse:
    """Promote one remote tool into a governed AgentHub Tool at revision 1.

    The result is an ordinary Tool. It binds to agents, publishes and is judged
    by ToolPolicy exactly as a builtin does; only the body that eventually runs
    lives somewhere else.
    """

    del workspace_id
    tool, revision = await service.import_tool(
        session,
        context,
        connection_id,
        remote_tool_name=payload.remote_tool_name,
        identity=payload.identity,
        name=payload.name,
        effect=payload.effect,
        risk_level=payload.risk_level,
        approval_policy=payload.approval_policy,
        timeout_seconds=payload.timeout_seconds,
    )
    return ToolResponse.model_validate(tool_projection(tool, revision))


@router.post(PREFIX + "/{connection_id}/diff-tools")
async def diff_discovered_tools(
    workspace_id: UUID,
    connection_id: UUID,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> list[McpToolDiff]:
    rows = await service.diff_discovered_tools(session, context, connection_id)
    return [McpToolDiff.model_validate(row) for row in rows]


@router.post(PREFIX + "/{connection_id}/sync-tools")
async def sync_discovered_tools(
    workspace_id: UUID,
    connection_id: UUID,
    payload: McpSyncRequest,
    context: WorkspaceExecutionContext = context_dependency,
    session: AsyncSession = db_session_dependency,
    service: McpConnectionService = service_dependency,
) -> list[McpSyncedTool]:
    rows = await service.sync_discovered_tools(
        session,
        context,
        connection_id,
        selections=[
            (item.tool_id, item.revision_id, item.remote_hash) for item in payload.selections
        ],
    )
    return [McpSyncedTool.model_validate(row) for row in rows]


__all__ = ["router"]
