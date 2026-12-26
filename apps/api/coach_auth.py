"""Backend-only Coach authentication, independent of browser login sessions."""

import os
import re
from dataclasses import dataclass
from secrets import compare_digest
from uuid import UUID

from fastapi import Request

from apps.api.dependencies import get_db_session_factory
from packages.control_plane.repositories import SqlAlchemyUserRepository
from packages.control_plane.services import TenantService
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext, WorkspaceExecutionContext


@dataclass(frozen=True)
class CoachAccess:
    context: WorkspaceExecutionContext
    subject_id: UUID
    agent_id: UUID


def _uuid(value: str) -> UUID:
    parsed = UUID(value)
    if not parsed.int or str(parsed) != value.lower():
        raise ValueError
    return parsed


def _single_header(request: Request, name: bytes) -> str:
    values = [value for key, value in request.headers.raw if key.lower() == name]
    return values[0].decode("latin-1") if len(values) == 1 else ""


async def coach_access(request: Request) -> CoachAccess:
    try:
        token = os.environ["AGENTHUB_COACH_TOKEN"]
        if len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise ValueError
        workspace_id = _uuid(os.environ["AGENTHUB_COACH_WORKSPACE_ID"])
        actor_id = _uuid(os.environ["AGENTHUB_COACH_ACTOR_ID"])
        agent_id = _uuid(os.environ["AGENTHUB_COACH_AGENT_ID"])
    except (KeyError, ValueError):
        raise AgentHubError("COACH_NOT_CONFIGURED", "Coach is unavailable.", 503) from None

    scheme, _, credential = _single_header(request, b"authorization").partition(" ")
    if (
        # A browser session belongs to the site. Never mix it with service identity,
        # even if a relay has also supplied valid Coach headers.
        any(key.lower() in (b"cookie", b"origin") for key, _ in request.headers.raw)
        or scheme.lower() != "bearer"
        or not credential.isascii()
        or not compare_digest(credential, token)
    ):
        raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401)
    try:
        subject_id = _uuid(_single_header(request, b"x-coach-subject"))
    except ValueError:
        raise AgentHubError("INVALID_COACH_SUBJECT", "Invalid Coach subject.", 400) from None

    # The external subject scopes conversations and never supplies the RBAC principal.
    principal = PrincipalContext(
        request_id=request.state.request_id,
        trace_id=getattr(request.state, "trace_id", request.state.request_id),
        user_id=str(actor_id),
    )
    factory = get_db_session_factory(request)
    async with factory() as session:
        actor = await SqlAlchemyUserRepository(session).get_by_id(actor_id)
        if actor is None or not actor.is_active:
            raise AgentHubError("FORBIDDEN", "Coach access denied.", 403)
        access = await TenantService().get_workspace_access(
            session, principal=principal, workspace_id=workspace_id
        )
        if "agent_run" not in access.context.permissions:
            raise AgentHubError("FORBIDDEN", "Coach access denied.", 403)
        return CoachAccess(context=access.context, subject_id=subject_id, agent_id=agent_id)
