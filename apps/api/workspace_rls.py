"""Install once at API composition, alongside create_database(workspace_rls=True)."""

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Request
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth_dependencies import get_current_principal
from apps.api.dependencies import get_db_session, get_db_session_factory
from apps.api.knowledge_dependencies import (
    get_agent_run_workspace_context,
    get_query_workspace_context,
    get_workspace_context,
)
from apps.api.schemas.citation_qa import CitationQaRequest
from packages.core.execution_context.models import PrincipalContext, WorkspaceExecutionContext
from packages.core.workspace_rls import WorkspaceSession, bind_workspace_session, workspace_scope


def _require_workspace_factory(request: Request) -> None:
    factory = get_db_session_factory(request)
    if factory.kw.get("sync_session_class") is not WorkspaceSession:
        raise RuntimeError("Workspace RLS requires create_database(workspace_rls=True)")


async def _shared(
    workspace_id: UUID,
    principal: Annotated[PrincipalContext, Depends(get_current_principal)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AsyncIterator[WorkspaceExecutionContext]:
    context = await get_workspace_context(workspace_id, principal, session)
    with workspace_scope(context):
        await bind_workspace_session(session)
        yield context


async def _stream(workspace_id: UUID, request: Request) -> AsyncIterator[WorkspaceExecutionContext]:
    _require_workspace_factory(request)
    context = await get_agent_run_workspace_context(workspace_id, request)
    with workspace_scope(context):
        yield context


async def _query(
    payload: CitationQaRequest, request: Request
) -> AsyncIterator[WorkspaceExecutionContext]:
    _require_workspace_factory(request)
    context = await get_query_workspace_context(payload, request)
    with workspace_scope(context):
        yield context


def install_workspace_rls(app: FastAPI) -> None:
    """Scope FastAPI's existing authorization dependencies through response completion."""
    bindings = {
        get_workspace_context: _shared,
        get_agent_run_workspace_context: _stream,
        get_query_workspace_context: _query,
    }
    if bindings.keys() & app.dependency_overrides.keys():
        raise RuntimeError("Workspace authorization dependency already overridden")
    app.dependency_overrides.update(bindings)
