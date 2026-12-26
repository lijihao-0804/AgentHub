"""Read-only operational evidence. The Coach boundary never serves this control API."""

import asyncio
import re
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from apps.api import knowledge_dependencies
from apps.api.dependencies import get_db_session_factory
from packages.control_plane.rbac import EVALUATION_READ
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.workspace_rls import workspace_scope
from packages.evaluation.online.voice import continuity_metrics, summarize_voice
from packages.evaluation.voice_cohorts import build_cohorts, session_evidence
from packages.evaluation.voice_snapshot import read_benchmarks
from packages.voice.ledger import safe_metrics
from packages.voice.models import VoiceTurn

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}/evaluations", tags=["evaluation"])
_MAX_TURNS = 2000
_PROFILE_HASH = r"^[a-f0-9]{64}$"


def _valid_profile(value: object) -> bool:
    return type(value) is str and re.fullmatch(_PROFILE_HASH, value) is not None


def _identity(context: WorkspaceExecutionContext, workspace_id: UUID) -> tuple[UUID, UUID]:
    try:
        actor = UUID(context.user_id or "")
        org = UUID(context.organization.organization_id)
        if (
            actor.int
            and org.int
            and workspace_id.int
            and context.workspace_id == str(workspace_id)
            and context.execution_origin == "API"
            and EVALUATION_READ in context.permissions
        ):
            return actor, org
    except (AttributeError, TypeError, ValueError):
        pass
    raise AgentHubError("FORBIDDEN", "Evaluation access denied.", 403)


async def get_agent_run_workspace_context(
    workspace_id: UUID,
    request: Request,
    context: Annotated[
        WorkspaceExecutionContext, Depends(knowledge_dependencies.get_agent_run_workspace_context)
    ],
) -> AsyncIterator[WorkspaceExecutionContext]:
    """Keep the normal RLS dependency and reauthenticate before response start."""
    identity = _identity(context, workspace_id)
    yield context
    # A fresh session also sees logout, expiry and account deactivation while
    # reading benchmarks or aggregating metrics. Never reuse the request cache.
    current = await knowledge_dependencies.get_agent_run_workspace_context(workspace_id, request)
    if _identity(current, workspace_id) != identity:
        raise AgentHubError("FORBIDDEN", "Evaluation access denied.", 403)


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hours: Literal["24", "168", "720"] = "24"
    agent_version_id: UUID | None = None
    profile_hash: str | None = Field(default=None, pattern=_PROFILE_HASH)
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
        profile_hash=turn.profile_hash if _valid_profile(turn.profile_hash) else None,
        metrics=safe_metrics(turn.metrics),
        estimated_cny=float(turn.estimated_cny) if turn.estimated_cny is not None else None,
    )


@router.get("/voice")
async def voice_summary(
    workspace_id: UUID,
    request: Request,
    response: Response,
    context: Annotated[
        WorkspaceExecutionContext, Depends(get_agent_run_workspace_context, scope="function")
    ],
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
    if window.profile_hash:
        stmt = stmt.where(VoiceTurn.profile_hash == window.profile_hash)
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
            profiles = [
                value
                for value in await session.scalars(
                    select(VoiceTurn.profile_hash)
                    .where(*scope)
                    .distinct()
                    .order_by(VoiceTurn.profile_hash)
                    .limit(200)
                )
                if _valid_profile(value)
            ]
            result = list(
                await session.scalars(
                    stmt.order_by(VoiceTurn.created_at.desc(), VoiceTurn.id.desc()).limit(
                        _MAX_TURNS + 1
                    )
                )
            )
    # The holdout is an independent experiment. Never slice its denominator
    # by live success, intent, time or playback status.
    benchmarks = []
    for row in await asyncio.to_thread(read_benchmarks, workspace_id):
        if not _valid_profile(row.get("profile_hash")):
            continue
        version = UUID(row["agent_version_id"])
        if version not in versions:
            versions.append(version)
        if row["profile_hash"] not in profiles:
            profiles.append(row["profile_hash"])
        if window.agent_version_id and version != window.agent_version_id:
            continue
        if window.profile_hash and row["profile_hash"] != window.profile_hash:
            continue
        benchmarks.append(row)
    turns = [_view(t) for t in result[:_MAX_TURNS]]
    # Keep the private grouping identity out of _view, including recent turns.
    continuity = session_evidence(
        (
            (
                row.workspace_id,
                row.subject_id,
                row.conversation_id,
                row.thread_id,
                row.agent_version_id,
                turn["profile_hash"],
            ),
            row.created_at,
            turn,
        )
        for row, turn in zip(result[:_MAX_TURNS], turns, strict=True)
    )
    # Keep failures in overall metrics even when the profile cannot identify a valid turn.
    identified = [turn for turn in turns if turn["profile_hash"] is not None]
    response.headers["Cache-Control"] = "private, no-store"
    return jsonable_encoder(
        dict(
            generated_at=now,
            hours=int(window.hours),
            versions=versions,
            profiles=profiles,
            cohorts=build_cohorts(identified),
            benchmarks=benchmarks,
            limited=len(result) > _MAX_TURNS,
            total=len(turns),
            statuses=dict(Counter(t["status"] for t in turns)),
            intents=dict(
                Counter(t["metrics"]["intent"] for t in turns if "intent" in t["metrics"])
            ),
            continuity=continuity,
            metrics=summarize_voice(turns) | continuity_metrics(turns, continuity["sessions"]),
            turns=identified[:50],
        )
    )
