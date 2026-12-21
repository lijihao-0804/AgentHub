"""Stop local SSE delivery on committed revocation in the single-process Coach service."""

from asyncio import Event
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from uuid import UUID

from anyio import CancelScope
from fastapi import Request
from starlette.types import Message, Send

from apps.api.run_stream_response import RunStreamResponse
from packages.agent_runtime.events import AgentEvent
from packages.core.errors.exceptions import AgentHubError

_Check = Callable[[], Awaitable[None]]


def _subscriptions(request: Request) -> dict[UUID, set[Event]]:
    state = request.app.state
    if not hasattr(state, "coach_subscriptions"):
        state.coach_subscriptions = {}
    return state.coach_subscriptions


def revoke_subscribers(request: Request, thread_id: UUID) -> None:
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
    ) -> None:
        self._revoked = Event()
        super().__init__(
            guarded_stream(request, thread_id, stream, check, on_unstarted, self._revoked),
            request,
            headers=headers,
            on_unstarted=on_unstarted,
        )

    async def stream_response(self, send: Send) -> None:
        async def deliver(message: Message) -> None:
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
    try:
        async with aclosing(stream):
            try:
                await check()
            except AgentHubError:
                return
            if stop.is_set():
                return
            started = True
            async for event in stream:
                if stop.is_set():
                    return
                yield event
    finally:
        listeners.discard(stop)
        if not listeners:
            del active[thread_id]
        if not started and on_unstarted is not None:
            with CancelScope(shield=True):
                await on_unstarted()
