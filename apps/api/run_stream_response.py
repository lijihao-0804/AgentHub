"""Request-scoped admission and SSE cleanup shared by run and turn routes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing

from anyio import CancelScope
from fastapi import Depends, Request
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from packages.agent_runtime.events import AgentEvent
from packages.agent_runtime.sse import sse_frames
from packages.core.http.admission import InProcessAdmissionController


async def admit_run_creation(request: Request) -> AsyncIterator[None]:
    controller: InProcessAdmissionController | None = getattr(
        request.app.state, "run_admission_controller", None
    )
    if controller is None:
        yield
        return
    async with controller.admit():
        yield


# Decorator dependencies run before auth/DB dependencies. Request scope includes
# sending headers and the final body, even when the iterator is never entered.
run_admission = Depends(admit_run_creation, scope="request")


class RunStreamResponse(StreamingResponse):
    def __init__(
        self,
        stream: AsyncGenerator[AgentEvent, None],
        request: Request,
        *,
        headers: dict[str, str] | None = None,
        on_unstarted: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._on_unstarted = on_unstarted
        check_delivery = getattr(getattr(request, "state", None), "check_run_delivery", None)

        async def events() -> AsyncIterator[AgentEvent]:
            # sse_frames schedules the first read in a task. It can be cancelled
            # before that task runs, even after response.start succeeds.
            async with aclosing(stream):
                self._on_unstarted = None
                async for event in stream:
                    if check_delivery is not None:
                        # Check after reading even a queued frame. Closing the subscription
                        # must not retry the operation or turn a rejected frame into a reply.
                        try:
                            allowed = await check_delivery()
                        except Exception:
                            return
                        if allowed is not True:
                            return
                    yield event

        self._frames = sse_frames(
            events(), heartbeat_seconds=request.app.state.settings.sse_heartbeat_seconds
        )
        super().__init__(
            self._frames,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **(headers or {})},
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A failed send leaves the generator suspended at yield.
            with CancelScope(shield=True):
                await self._frames.aclose()
                if self._on_unstarted is not None:
                    await self._on_unstarted()

    async def stream_response(self, send: Send) -> None:
        # Starlette's disconnect listener cancels its AnyIO scope repeatedly.
        # Deliver cancellation once so a pending SSE read can await unsubscribe
        # in its finally block before the request releases its slot.
        sender = asyncio.create_task(super().stream_response(send))
        try:
            await asyncio.shield(sender)
        except asyncio.CancelledError:
            sender.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(sender, return_exceptions=True)
            raise
