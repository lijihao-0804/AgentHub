"""Loop-local exclusive leases for task-affine MCP session contexts."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import Context
from dataclasses import dataclass, field
from uuid import UUID


@dataclass(frozen=True)
class SessionKey:
    workspace_id: UUID
    connection_id: UUID
    fingerprint: bytes = field(repr=False)


@dataclass
class _Entry[T, S]:
    key: SessionKey
    state: S
    ready: asyncio.Future[T]
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    owner: asyncio.Task[None] = field(init=False)
    idle_since: float | None = None
    timer: asyncio.TimerHandle | None = None

    def retire(self) -> None:
        if self.timer:
            self.timer.cancel()
        self.stop.set()


class McpSessionPool[T, S]:
    """Bound both opening and live sessions. Drain active leases on shutdown.

    SDK task groups must enter and exit in the same task. Only that owner
    manages the context. A borrower runs the RPC under its own deadline.
    """

    def __init__(self, *, max_sessions: int = 16, idle_ttl_seconds: float = 30) -> None:
        if type(max_sessions) is not int or max_sessions < 1:
            raise ValueError("max_sessions must be a positive integer")
        if not math.isfinite(idle_ttl_seconds) or idle_ttl_seconds <= 0:
            raise ValueError("idle_ttl_seconds must be finite and positive")
        self._limit = max_sessions
        self._ttl = idle_ttl_seconds
        self._entries: dict[tuple[UUID, UUID], _Entry[T, S]] = {}
        self._changed = asyncio.Event()
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None

    def _current_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("MCP session pool belongs to a different event loop")
        return loop

    async def _own(self, entry: _Entry[T, S], manager: AbstractAsyncContextManager[T]) -> None:
        try:
            async with manager as client:
                entry.ready.set_result(client)
                await entry.stop.wait()
        except BaseException as exc:
            if not entry.ready.done():
                entry.ready.set_exception(exc)
            elif not isinstance(exc, Exception):
                raise
            # A teardown failure cannot change an already returned RPC result.

    def _finished(self, entry: _Entry[T, S]) -> None:
        entry.retire()
        if not entry.ready.done():
            entry.ready.cancel()
        elif not entry.ready.cancelled():
            entry.ready.exception()  # a cancelled borrower may have left during startup
        del self._entries[entry.key.workspace_id, entry.key.connection_id]
        self._changed.set()

    async def _acquire(
        self, key: SessionKey, state: S, factory: Callable[[], AbstractAsyncContextManager[T]]
    ) -> _Entry[T, S]:
        loop = self._current_loop()
        slot = (key.workspace_id, key.connection_id)
        # No suspension between inspecting capacity and reserving a slot.
        while not self._closed:
            entry = self._entries.get(slot)
            if entry is not None:
                if entry.idle_since is not None and not entry.stop.is_set():
                    if (
                        entry.key == key
                        and not entry.owner.done()
                        and loop.time() - entry.idle_since < self._ttl
                    ):
                        if entry.timer:
                            entry.timer.cancel()
                        entry.idle_since = None
                        return entry
                    entry.retire()
            elif len(self._entries) < self._limit:
                entry = _Entry(key, state, loop.create_future())
                manager = factory()
                self._entries[slot] = entry
                entry.owner = loop.create_task(self._own(entry, manager), context=Context())
                entry.owner.add_done_callback(
                    lambda _, e=entry: self._finished(e), context=Context()
                )
                return entry
            elif not any(e.stop.is_set() for e in self._entries.values()):
                for candidate in self._entries.values():
                    if candidate.idle_since is not None:
                        candidate.retire()
                        break
            self._changed.clear()
            await self._changed.wait()
        raise RuntimeError("MCP session pool closed")

    @asynccontextmanager
    async def lease(
        self, key: SessionKey, state: S, factory: Callable[[], AbstractAsyncContextManager[T]]
    ) -> AsyncIterator[tuple[T, S]]:
        entry = await self._acquire(key, state, factory)
        try:
            client = await asyncio.shield(entry.ready)
            yield client, entry.state
        except BaseException:
            entry.retire()
            if not entry.ready.done():
                entry.owner.cancel()
            raise
        else:
            if self._closed or entry.owner.done():
                entry.retire()
            else:
                loop = asyncio.get_running_loop()
                # Maintain LRU order even when several releases share a clock tick.
                slot = (key.workspace_id, key.connection_id)
                self._entries[slot] = self._entries.pop(slot)
                entry.idle_since = loop.time()
                entry.timer = loop.call_later(self._ttl, entry.retire, context=Context())
            self._changed.set()

    async def aclose(self) -> None:
        self._current_loop()
        self._closed = True
        self._changed.set()
        while self._entries:
            for entry in self._entries.values():
                if entry.idle_since is not None:
                    entry.retire()
            self._changed.clear()
            await self._changed.wait()
