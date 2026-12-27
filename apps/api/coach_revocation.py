"""Local commit signals plus fresh, cross-instance delivery checks for Coach HTTP."""

import asyncio
from asyncio import Event
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from time import monotonic
from uuid import UUID

from anyio import CancelScope
from fastapi import Request
from sqlalchemy import and_, select
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import Message, Send

from apps.api.coach_auth import CoachAccess
from apps.api.dependencies import get_db_session_factory
from apps.api.run_stream_response import RunStreamResponse
from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import resolve_permissions
from packages.core.errors.exceptions import AgentHubError
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from packages.threads.models import AgentThread, ThreadTurn

_Check = Callable[[], Awaitable[None]]
IDLE_CHECK_SECONDS = 1.0
DELIVERY_TTL_SECONDS = 0.2


class DeliveryWindow:
    """A single subscribed stream's positive verdict. Never shared across requests."""

    def __init__(self) -> None:
        self._until = 0.0

    async def verify(self, check: _Check, stop: Event, *, continuous: bool) -> bool:
        # A local commit is authoritative even when a fresh SQL read is in flight.
        if stop.is_set():
            return False
        started = monotonic()
        if continuous and started < self._until:
            return True
        self._until = 0.0
        if not await allowed(check, stop):
            return False
        # Never extend a window on hits, or by the duration of a slow query.
        if continuous:
            self._until = started + DELIVERY_TTL_SECONDS
        return True


def pin_delivery(
    request: Request,
    access: CoachAccess,
    conversation_id: UUID,
    thread_id: UUID,
    *,
    run_id: UUID | None = None,
    turn_id: UUID | None = None,
    version_id: UUID | None = None,
) -> None:
    """Pin the resolved identities for this request's fresh delivery reads."""
    if not getattr(request.app.state, "dedicated_coach", False):
        return
    factory = get_db_session_factory(request)
    context = access.context
    workspace = UUID(context.workspace_id)
    actor = UUID(context.user_id or "")
    org = UUID(context.organization.organization_id)
    # A single indexed statement per refresh, including fresh RBAC. Neither
    # Run text nor the view/step projection is loaded on the hot path.
    stmt = (
        select(OrganizationMembership.role, WorkspaceMembership.role)
        .select_from(CoachBinding)
        .join(User, User.id == CoachBinding.actor_id)
        .join(Workspace, Workspace.id == CoachBinding.workspace_id)
        .join(
            OrganizationMembership,
            and_(
                OrganizationMembership.organization_id == Workspace.organization_id,
                OrganizationMembership.user_id == User.id,
            ),
        )
        .outerjoin(
            WorkspaceMembership,
            and_(
                WorkspaceMembership.workspace_id == Workspace.id,
                WorkspaceMembership.organization_id == Workspace.organization_id,
                WorkspaceMembership.user_id == User.id,
            ),
        )
        .join(AgentThread, AgentThread.id == CoachBinding.thread_id)
        .where(
            User.is_active.is_(True),
            Workspace.organization_id == org,
            CoachBinding.workspace_id == workspace,
            CoachBinding.actor_id == actor,
            CoachBinding.subject_id == access.subject_id,
            CoachBinding.agent_id == access.agent_id,
            CoachBinding.conversation_id == conversation_id,
            CoachBinding.thread_id == thread_id,
            CoachBinding.revoked_at.is_(None),
            AgentThread.workspace_id == workspace,
            AgentThread.agent_id == access.agent_id,
            AgentThread.created_by == actor,
        )
    )
    if run_id is not None:
        stmt = (
            stmt.join(AgentRun, AgentRun.thread_id == AgentThread.id)
            .join(AgentVersion, AgentVersion.id == AgentRun.agent_version_id)
            .join(ThreadTurn, ThreadTurn.id == AgentRun.thread_turn_id)
            .join(
                CoachRequest,
                and_(
                    CoachRequest.workspace_id == workspace,
                    CoachRequest.thread_id == thread_id,
                    CoachRequest.client_token == ThreadTurn.client_token,
                ),
            )
            .where(
                AgentRun.id == run_id,
                AgentRun.created_by == actor,
                AgentRun.workspace_id == workspace,
                AgentRun.is_evaluation.is_(False),
                AgentRun.resolved_spec_hash == AgentVersion.resolved_spec_hash,
                AgentVersion.workspace_id == workspace,
                AgentVersion.agent_id == access.agent_id,
                ThreadTurn.workspace_id == workspace,
                ThreadTurn.thread_id == thread_id,
                ThreadTurn.agent_run_id == run_id,
                ThreadTurn.agent_version_id == AgentRun.agent_version_id,
                ThreadTurn.legacy_recovery_required.is_(False),
            )
        )
        if turn_id is not None:
            stmt = stmt.where(ThreadTurn.id == turn_id)
        if version_id is not None:
            stmt = stmt.where(AgentRun.agent_version_id == version_id)

    async def check() -> None:
        async with factory() as session:
            roles = (await session.execute(stmt)).one_or_none()
        if roles is None or "agent_run" not in resolve_permissions(*roles):
            raise AgentHubError("THREAD_NOT_FOUND", "The thread was not found.", 404)

    request.scope["agenthub.coach.check"] = check


async def allowed(check: _Check, stop: Event) -> bool:
    if not stop.is_set():
        try:
            async with asyncio.timeout(2):
                await check()
        except (AgentHubError, SQLAlchemyError, TimeoutError):
            stop.set()
    return not stop.is_set()


def _subscriptions(request: Request) -> dict[UUID, set[Event]]:
    state = request.app.state
    if not hasattr(state, "coach_subscriptions"):
        state.coach_subscriptions = {}
    return state.coach_subscriptions


def revoke_subscribers(request: Request, thread_id: UUID) -> None:
    questions = getattr(request.app.state, "voice_questions", None)
    if questions is not None:
        questions.discard(thread_id)
    # The boundary tracks requests that may still be resolving a Thread or Run.
    for stop in getattr(request, "scope", {}).get("agenthub.coach.pending", ()):
        stop.set()
    for stop in _subscriptions(request).get(thread_id, ()):
        stop.set()


class CoachStreamResponse(RunStreamResponse):
    """Check again after asynchronous framing, immediately before the ASGI handoff."""

    def __init__(
        self,
        request: Request,
        thread_id: UUID,
        stream: AsyncGenerator[AgentEvent, None],
        check: _Check,
        *,
        headers: dict[str, str] | None = None,
        on_unstarted: _Check | None = None,
        recheck: _Check | None = None,
    ) -> None:
        scope = getattr(request, "scope", {})
        self._revoked = scope.get("agenthub.coach.stop") or Event()
        self._check = scope.get("agenthub.coach.check", recheck or check)
        # The dedicated boundary checks *after* all inner middleware queues.
        # A standalone response has to enforce the same rule at its own send.
        self._outer_check = "agenthub.coach.stop" in scope and "agenthub.coach.check" in scope
        super().__init__(
            guarded_stream(
                request, thread_id, stream, check, on_unstarted, self._revoked, self._check
            ),
            request,
            headers={**(headers or {}), "Cache-Control": "no-store"},
            on_unstarted=on_unstarted,
        )

    async def stream_response(self, send: Send) -> None:
        async def deliver(message: Message) -> None:
            if (
                not self._outer_check
                and message["type"] == "http.response.body"
                and message.get("body")
            ):
                await allowed(self._check, self._revoked)
            if self._revoked.is_set() and message["type"] == "http.response.body":
                if message.get("more_body"):
                    return
                message = {**message, "body": b""}
            await send(message)

        await super().stream_response(deliver)


async def guarded_stream(
    request: Request,
    thread_id: UUID,
    stream: AsyncGenerator[AgentEvent, None],
    check: _Check,
    on_unstarted: _Check | None = None,
    signal: Event | None = None,
    recheck: _Check | None = None,
) -> AsyncGenerator[AgentEvent, None]:
    """Cover the gap between response creation and the first ASGI read.

    A revocation cannot retract already delivered bytes or cancel a provider
    call that already started. Every new request checks the persistent binding.
    """
    active = _subscriptions(request)
    stop = signal if signal is not None else Event()
    listeners = active.setdefault(thread_id, set())
    listeners.add(stop)
    started = False

    async def read() -> AgentEvent | None:
        nonlocal started
        # Revocation may win between scheduling the read and entering the task.
        if stop.is_set():
            return None
        started = True
        return await anext(stream, None)

    try:
        async with aclosing(stream):
            if stop.is_set():
                return
            # Both the initial ownership query and a silent upstream can
            # otherwise hold a revoked subscription and its admission slot.
            pending: asyncio.Future[bool | AgentEvent | None] = asyncio.create_task(
                allowed(check, stop)
            )
            revoked = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait((pending, revoked), return_when=asyncio.FIRST_COMPLETED)
                if stop.is_set() or not pending.result():
                    return
                if (
                    recheck is not None
                    and recheck is not check
                    and not await allowed(recheck, stop)
                ):
                    return
                while not stop.is_set():
                    pending = asyncio.create_task(read())
                    while not await _ready(pending, revoked):
                        if not await allowed(recheck or check, stop):
                            return
                    if stop.is_set() or (event := pending.result()) is None:
                        return
                    if recheck is None and not await allowed(check, stop):
                        return
                    yield event
            finally:
                tasks = [revoked, pending]
                for task in tasks:
                    task.cancel()
                with CancelScope(shield=True):
                    await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        listeners.discard(stop)
        if not listeners:
            del active[thread_id]
        if not started and on_unstarted is not None:
            with CancelScope(shield=True):
                await on_unstarted()


async def _ready(pending, revoked) -> bool:
    done, _ = await asyncio.wait(
        (pending, revoked), timeout=IDLE_CHECK_SECONDS, return_when=asyncio.FIRST_COMPLETED
    )
    return bool(done)
