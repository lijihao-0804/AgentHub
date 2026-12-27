"""Backend-only voice admission. No media, credentials or session cache in a grant.

Like Django Channels' long-lived consumer guidance, re-read authorization while
idle (https://channels.readthedocs.io/en/stable/topics/authentication.html).
The socket owner must also recheck at dispatch and delivery boundaries and
race pending I/O against the event. Polling cannot retract in-flight bytes.
"""

import asyncio
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

from anyio import CancelScope
from fastapi import Request, WebSocket
from sqlalchemy import select
from sqlalchemy.orm import with_loader_criteria

from apps.api.coach_auth import CoachAccess, _single_header, coach_access
from apps.api.coach_boundary import voice_conversation
from apps.api.coach_keys import BEARER, keys, matches
from apps.api.coach_revocation import _subscriptions
from apps.api.coach_turns import coach_threads
from apps.api.coach_version import require_coach_version
from apps.api.dependencies import get_db_session_factory
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import WORKSPACE_READ, resolve_permissions
from packages.core.errors.exceptions import AgentHubError
from packages.core.workspace_rls import workspace_scope
from packages.threads.coach_binding import CoachBindings
from packages.threads.coach_models import CoachBinding
from packages.threads.models import AgentThread

_POLL_SECONDS = 1.0
_CHECK_TIMEOUT = 3.0


@dataclass(frozen=True)
class VoiceGrant:
    access: CoachAccess
    conversation_id: UUID
    thread_id: UUID
    request_key: str
    agent_version_id: UUID


def _request(ws: WebSocket) -> Request:
    # Starlette's Request requires an HTTP scope. Project only the shared
    # HTTPConnection fields used by Coach; never consume a websocket frame.
    if not getattr(ws.state, "request_id", None):
        ws.state.request_id = str(uuid4())
    return Request(
        {
            "type": "http",
            "app": ws.app,
            "state": ws.scope["state"],
            "headers": ws.scope.get("headers", []),
        }
    )


def _denied() -> AgentHubError:
    return AgentHubError("FORBIDDEN", "Voice access denied.", 403)


async def _resolve(ws: WebSocket, conversation_id: UUID) -> VoiceGrant:
    if not isinstance(conversation_id, UUID) or voice_conversation(ws.scope) != conversation_id:
        raise _denied()
    request = _request(ws)
    key = _single_header(request, b"x-voice-request")
    if not re.fullmatch("[0-9a-f]{32}", key):
        raise AgentHubError("VALIDATION_ERROR", "Invalid voice request.", 422)

    access = await coach_access(request)
    context = access.context
    if (
        context.execution_origin != "API"
        or not {WORKSPACE_READ, "agent_run"} <= context.permissions
    ):
        raise _denied()
    context = context.model_copy(
        update={"permissions": context.permissions & {"agent_run", WORKSPACE_READ}}
    )
    access = replace(access, context=context)
    factory = get_db_session_factory(request)
    with workspace_scope(context):
        bindings = CoachBindings(factory)
        keys = dict(
            subject_id=access.subject_id, agent_id=access.agent_id, conversation_id=conversation_id
        )
        thread_id = await bindings.require(context, **keys)
        thread, version = await coach_threads(factory).resolve_agent_version(context, thread_id)
        if (
            thread.id != thread_id
            or thread.agent_id != access.agent_id
            or thread.created_by != UUID(context.user_id or "")
            or thread.workspace_id != UUID(context.workspace_id)
        ):
            raise _denied()
        spec = await require_coach_version(factory, access, version)
        # VoiceTurn has no AgentRun account or verified CNY/USD conversion.
        # Never let this adapter silently bypass a frozen USD run ceiling.
        if spec.runtime.get("max_cost_micro_usd") is not None:
            raise AgentHubError("VOICE_NOT_CONFIGURED", "Voice budget unavailable.", 503)
    grant = VoiceGrant(access, conversation_id, thread_id, key, version)
    # A DELETE or a role change can commit during publication resolution.
    await _bound_read(ws, grant)
    return grant


async def authorize_voice(ws: WebSocket, conversation_id: UUID) -> VoiceGrant:
    """Authenticate before accept. Never reserve or create a conversation."""
    try:
        async with asyncio.timeout(_CHECK_TIMEOUT):
            return await _resolve(ws, conversation_id)
    except AgentHubError as exc:
        if exc.status_code < 500:
            raise
    except Exception:
        pass
    raise AgentHubError("VOICE_UNAVAILABLE", "Voice is unavailable.", 503) from None


async def _finish_read(check):
    """Let bounded reads release their pooled connections on interruption."""
    task = asyncio.create_task(check)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            await asyncio.gather(task, return_exceptions=True)
        raise


async def recheck_voice(ws: WebSocket, grant: VoiceGrant, media_only: bool = False) -> None:
    """Reject identity, binding, permissions or publication drift on a live socket."""
    if media_only:
        return await recheck_delivery(ws, grant)
    if await _finish_read(authorize_voice(ws, grant.conversation_id)) != grant:
        raise _denied()


async def recheck_delivery(ws: WebSocket, grant: VoiceGrant) -> None:
    """One fresh joined read between full admission, dispatch and idle checks."""
    await _finish_read(_bound_read(ws, grant))


def _live_scope(grant: VoiceGrant):
    """Pin the admitted roles as well as the binding in one statement snapshot."""
    ctx = grant.access.context
    org = ctx.organization
    actor = UUID(ctx.user_id or "")
    workspace = UUID(ctx.workspace_id)
    organization = UUID(org.organization_id)
    if (
        ctx.execution_origin != "API"
        or not {WORKSPACE_READ, "agent_run"} <= ctx.permissions
        or "agent_run" not in resolve_permissions(org.org_role, ctx.workspace_role)
    ):
        raise _denied()
    scope = (
        select(User.id)
        .join(OrganizationMembership, OrganizationMembership.user_id == User.id)
        .join(Workspace, Workspace.organization_id == OrganizationMembership.organization_id)
        .join(AgentThread, AgentThread.workspace_id == Workspace.id)
        .where(
            User.id == actor,
            User.is_active.is_(True),
            Workspace.id == workspace,
            Workspace.organization_id == organization,
            OrganizationMembership.role == org.org_role,
            AgentThread.id == grant.thread_id,
            AgentThread.created_by == actor,
            AgentThread.agent_id == grant.access.agent_id,
        )
    )
    # Organization owners/admins need no workspace membership.
    if ctx.workspace_role is not None:
        scope = scope.join(
            WorkspaceMembership, WorkspaceMembership.workspace_id == Workspace.id
        ).where(
            WorkspaceMembership.organization_id == organization,
            WorkspaceMembership.user_id == actor,
            WorkspaceMembership.role == ctx.workspace_role,
        )
    return with_loader_criteria(CoachBinding, scope.exists())


async def _bound_read(ws: WebSocket, grant: VoiceGrant) -> None:
    try:
        async with asyncio.timeout(_CHECK_TIMEOUT):
            access = grant.access
            request = _request(ws)
            scheme, _, token = _single_header(request, b"authorization").partition(" ")
            if (
                voice_conversation(ws.scope) != grant.conversation_id
                or scheme.lower() != "bearer"
                or not token
                or not matches(token, keys(os.environ, BEARER))
                or os.getenv("AGENTHUB_COACH_ACTOR_ID", "").lower() != access.context.user_id
                or os.getenv("AGENTHUB_COACH_AGENT_ID", "").lower() != str(access.agent_id)
                or os.getenv("AGENTHUB_COACH_WORKSPACE_ID", "").lower()
                != access.context.workspace_id
                or request.state.request_id != access.context.request_id
                or _single_header(request, b"x-voice-request") != grant.request_key
                or _single_header(request, b"x-coach-subject").lower() != str(access.subject_id)
            ):
                raise _denied()
            with workspace_scope(access.context):
                factory = get_db_session_factory(request)
                workspace = UUID(access.context.workspace_id)
                actor = UUID(access.context.user_id or "")
                async with factory() as session:
                    row = await session.get(
                        CoachBinding,
                        (workspace, grant.conversation_id),
                        options=[_live_scope(grant)],
                        populate_existing=True,
                    )
                if (
                    row is None
                    or row.revoked_at is not None
                    or row.workspace_id != workspace
                    or row.actor_id != actor
                    or row.agent_id != access.agent_id
                    or row.subject_id != access.subject_id
                    or row.conversation_id != grant.conversation_id
                    or row.thread_id != grant.thread_id
                ):
                    raise _denied()
                return
    except AgentHubError as exc:
        if exc.status_code < 500:
            raise
    except Exception:
        pass
    raise AgentHubError("VOICE_UNAVAILABLE", "Voice is unavailable.", 503) from None


class VoiceStop(asyncio.Event):
    """Cancel outstanding transport awaits in the same loop turn as revocation."""

    def __init__(self):
        super().__init__()
        self.sends: set[CancelScope] = set()

    def set(self) -> None:
        super().set()
        # Do not cancel the reader, billing or the websocket owner. An event
        # waiter alone can lose the race to a writable network buffer.
        for send in tuple(self.sends):
            send.cancel()


@asynccontextmanager
async def watch_voice(ws: WebSocket, grant: VoiceGrant) -> AsyncIterator[asyncio.Event]:
    """Share Coach's after-commit signal; independently detect other workers' commits."""
    revoked = VoiceStop()
    registry = _subscriptions(_request(ws))
    listeners = registry.setdefault(grant.thread_id, set())
    listeners.add(revoked)

    async def monitor() -> None:
        while not revoked.is_set():
            try:
                await asyncio.wait_for(revoked.wait(), _POLL_SECONDS)
                return
            except TimeoutError:
                pass
            try:
                await recheck_voice(ws, grant)
            except Exception:
                revoked.set()
                return

    task = None
    try:
        # Subscribe before checking to close the handshake-to-watch gap.
        try:
            await recheck_voice(ws, grant)
        except AgentHubError:
            revoked.set()
        if not revoked.is_set():
            task = asyncio.create_task(monitor())
        yield revoked
    finally:
        listeners.discard(revoked)
        if not listeners:
            del registry[grant.thread_id]
        if task is not None:
            task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(task, return_exceptions=True)
