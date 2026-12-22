"""Read-only operational evidence. The Coach boundary never serves this control API."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select

from apps.api.dependencies import get_db_session_factory
from apps.api.knowledge_dependencies import get_agent_run_workspace_context
from packages.control_plane.rbac import EVALUATION_READ
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.workspace_rls import workspace_scope
from packages.evaluation.online.voice import summarize_voice
from packages.voice.ledger import safe_metrics
from packages.voice.models import VoiceTurn

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}/evaluations", tags=["evaluation"])
_MAX_TURNS = 2000


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hours: Literal["24", "168", "720"] = "24"
    agent_version_id: UUID | None = None
    intent: Literal["tech", "social", "control"] | None = None
    interview_mode: Literal["project", "interview", "answer"] | None = None
    status: Literal["SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN_OUTCOME"] | None = None


def _window(request: Request) -> Window:
    values = request.query_params
    try:
        if len(values) != len(values.multi_items()):
            raise ValueError
        return Window.model_validate(dict(values))
    except (ValidationError, ValueError):
        raise AgentHubError("VALIDATION_ERROR", "Invalid voice filters.", 422) from None


def _view(turn):
    # Never serialize an ORM entity, foreign identifier or arbitrary JSON directly.
    return dict(
        turn_id=str(turn.id),
        agent_version_id=str(turn.agent_version_id),
        created_at=turn.created_at.isoformat(),
        status=turn.status,
        profile_hash=turn.profile_hash,
        metrics=safe_metrics(turn.metrics),
        estimated_cny=float(turn.estimated_cny) if turn.estimated_cny is not None else None,
    )


@router.get("/voice")
async def voice_summary(
    workspace_id: UUID,
    request: Request,
    response: Response,
    context: Annotated[WorkspaceExecutionContext, Depends(get_agent_run_workspace_context)],
):
    if str(context.workspace_id) != str(workspace_id) or EVALUATION_READ not in context.permissions:
        raise AgentHubError("FORBIDDEN", "Evaluation access denied.", 403)
    window = _window(request)
    now = datetime.now(UTC)
    scope = (
        VoiceTurn.workspace_id == workspace_id,
        VoiceTurn.created_at >= now - timedelta(hours=int(window.hours)),
        VoiceTurn.status.in_(("SUCCEEDED", "CANCELLED", "FAILED", "UNKNOWN_OUTCOME")),
    )
    stmt = select(VoiceTurn).where(*scope)
    if window.agent_version_id:
        stmt = stmt.where(VoiceTurn.agent_version_id == window.agent_version_id)
    if window.intent:
        stmt = stmt.where(VoiceTurn.metrics["intent"].astext == window.intent)
    if window.interview_mode:
        stmt = stmt.where(VoiceTurn.metrics["interview_mode"].astext == window.interview_mode)
    if window.status:
        stmt = stmt.where(VoiceTurn.status == window.status)
    factory = get_db_session_factory(request)
    with workspace_scope(context):
        async with factory() as session:
            versions = list(
                await session.scalars(
                    select(VoiceTurn.agent_version_id)
                    .where(*scope)
                    .distinct()
                    .order_by(VoiceTurn.agent_version_id)
                    .limit(200)
                )
            )
            result = list(
                await session.scalars(
                    stmt.order_by(VoiceTurn.created_at.desc(), VoiceTurn.id.desc()).limit(
                        _MAX_TURNS + 1
                    )
                )
            )
    turns = [_view(t) for t in result[:_MAX_TURNS]]
    response.headers["Cache-Control"] = "private, no-store"
    return jsonable_encoder(
        dict(
            generated_at=now,
            hours=int(window.hours),
            versions=versions,
            limited=len(result) > _MAX_TURNS,
            total=len(turns),
            statuses=dict(Counter(t["status"] for t in turns)),
            intents=dict(
                Counter(t["metrics"]["intent"] for t in turns if "intent" in t["metrics"])
            ),
            metrics=summarize_voice(turns),
            turns=turns[:50],
        )
    )
