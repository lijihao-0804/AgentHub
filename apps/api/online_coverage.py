"""Workspace-scoped online evaluation coverage. Counts only, no user records."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Request, Response
from pydantic import BaseModel, ConfigDict, ValidationError

from apps.api.dependencies import get_db_session_factory
from apps.api.routes.voice_evaluation import get_agent_run_workspace_context
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.workspace_rls import workspace_scope
from packages.evaluation.online.ui_channels import ui_channels
from packages.evaluation.online.voice_channels import voice_channels
from packages.feedback.coverage import online_coverage


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hours: Literal["24", "168"] = "24"
    policy_id: UUID | None = None


async def coverage_summary(
    workspace_id: UUID,
    request: Request,
    response: Response,
    context: Annotated[
        WorkspaceExecutionContext, Depends(get_agent_run_workspace_context, scope="function")
    ],
):
    """One point-in-time view with independent units and explicit missing evidence."""
    try:
        query = request.query_params
        if len(query.multi_items()) != len(query):
            raise ValueError
        selection = _Selection.model_validate(dict(query))
    except (ValidationError, ValueError):
        raise AgentHubError("VALIDATION_ERROR", "Invalid coverage window.", 422) from None
    factory = get_db_session_factory(request)
    with workspace_scope(context):
        async with factory() as session, session.begin():
            # Acquire a fresh snapshot before any metrics query. The dependency
            # authenticates again outside this transaction before sending.
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            end = datetime.now(UTC)
            start = end - timedelta(hours=int(selection.hours))
            try:
                result = await online_coverage(
                    session, workspace_id, policy_id=selection.policy_id, start=start, end=end
                )
            except ValueError:
                raise AgentHubError(
                    "ONLINE_POLICY_NOT_FOUND", "Published policy not found.", 404
                ) from None
            result["voice"] = await voice_channels(
                session, workspace_id=workspace_id, start=start, end=end
            )
            result["ui"] = await ui_channels(
                session, workspace_id=workspace_id, start=start, end=end
            )
    response.headers["Cache-Control"] = "private, no-store"
    return {"window_start": start, "window_end": end, **result}
