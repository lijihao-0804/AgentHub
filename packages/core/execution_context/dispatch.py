"""Revocable dispatch permission inherited by child tasks, never by stored specs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

_claim: ContextVar[tuple[UUID, str | None, str] | None] = ContextVar("action_claim", default=None)


@contextmanager
def bind_action_claim(run_id: UUID, owner: str | None, logical_id: str) -> Iterator[None]:
    token = _claim.set((run_id, owner, logical_id))
    try:
        yield
    finally:
        _claim.reset(token)


def current_action_claim() -> tuple[UUID, str | None, str] | None:
    return _claim.get()


@dataclass(slots=True)
class DispatchFence:
    active: Callable[[], Awaitable[bool]]
    stopped: asyncio.Event
    deadline: float | None
    parent_stopped: asyncio.Event | None = None
    lost: bool = False
    consume: Callable[[], Awaitable[bool]] | None = None
    parent: DispatchFence | None = None

    async def take(self) -> bool:
        """A write is consumed at the executor or transport, never at a handshake."""
        if self.consume is None:
            return self.live()
        if not self.live():
            return False
        try:
            if not await self.consume():
                self.lost = True
        except Exception:
            self.lost = True
        return self.live()

    def live(self) -> bool:
        return (
            not self.stopped.is_set()
            and not self.lost
            and (self.parent is None or self.parent.live())
            and not (self.parent_stopped and self.parent_stopped.is_set())
            and (self.deadline is None or asyncio.get_running_loop().time() < self.deadline)
        )

    async def allowed(self) -> bool:
        if not self.live():
            return False
        try:
            if not await self.active():
                self.lost = True
        except Exception:
            # Ownership cannot be proved. Do not let retry/fallback bypass this refusal.
            self.lost = True
        return self.live()


_current: ContextVar[DispatchFence | None] = ContextVar("dispatch_fence", default=None)


@contextmanager
def bind_dispatch_fence(fence: DispatchFence | None) -> Iterator[None]:
    token = _current.set(fence)
    try:
        yield
    finally:
        _current.reset(token)


def current_dispatch_fence() -> DispatchFence | None:
    return _current.get()


async def check_dispatch() -> None:
    fence = _current.get()
    if fence is not None and not await fence.allowed():
        raise asyncio.CancelledError("Execution no longer authorized")
