"""Production MCP clients belong to the serving loop, across requests and runs."""

import asyncio
from collections import deque
from contextvars import Context
from dataclasses import dataclass, field
from uuid import UUID

from packages.core.config.settings import Settings
from packages.mcp.client import McpClientAdapter

_LOOP_ATTR = "_agenthub_mcp_clients"


@dataclass
class ConnectionGuard:
    """Loop-confined. Old in-flight completions cannot close a newer circuit."""

    last_used: float = 0
    active: int = 0
    failures: int = 0
    reopen_at: float = 0
    generation: int = 0
    probing: bool = False
    _starts: deque[float] = field(default_factory=deque, repr=False)

    def admit_rate(self, now: float, qps: int) -> bool:
        """Share a rolling second of admissions across calls, retries and receipts."""
        if not qps:
            return True
        while self._starts and self._starts[0] <= now - 1:
            self._starts.popleft()
        if len(self._starts) >= qps:
            return False
        self._starts.append(now)
        self.last_used = now
        return True

    def enter(self, now: float, *, qps: int = 0) -> str | None:
        if self.probing or now < self.reopen_at:
            return "MCP_CIRCUIT_OPEN"
        if self.active >= 4:
            return "MCP_CONCURRENCY_LIMIT"
        if not self.admit_rate(now, qps):
            return "MCP_RATE_LIMIT"
        self.probing = bool(self.reopen_at)
        self.active += 1
        return None

    def leave(self, generation: int, now: float, healthy: bool | None) -> None:
        self.last_used = now
        self.active -= 1
        if generation != self.generation:
            return
        probe = self.probing
        self.probing = False
        if healthy:
            self.failures = 0
            self.reopen_at = 0
        elif healthy is False or probe:
            self.failures += 1
            if self.failures >= 3:
                self.reopen_at = now + 30
                self.generation += 1


class _Clients:
    def __init__(self) -> None:
        self.guards: dict[tuple[UUID, UUID], ConnectionGuard] = {}
        self.current: McpClientAdapter | None = None
        self.draining: set[asyncio.Task[None]] = set()

    def retire(self) -> None:
        if self.current is None:
            return
        # Let already dispatched calls finish without blocking new settings.
        task = asyncio.create_task(self.current.aclose(), context=Context())
        self.current = None
        self.draining.add(task)
        task.add_done_callback(self.draining.discard, context=Context())


def _clients() -> _Clients:
    loop = asyncio.get_running_loop()
    clients: _Clients | None = getattr(loop, _LOOP_ATTR, None)
    if clients is None:
        clients = _Clients()
        setattr(loop, _LOOP_ATTR, clients)
    return clients


def connection_guard(workspace: UUID, connection: UUID) -> ConnectionGuard:
    guards = _clients().guards
    key = workspace, connection
    if key not in guards:
        guard = guards[key] = ConnectionGuard()

        def expire() -> None:
            if guard.active or guard.last_used + 300 > loop.time():
                loop.call_later(300, expire, context=Context())
            else:
                guards.pop(key, None)

        loop = asyncio.get_running_loop()
        loop.call_later(300, expire, context=Context())
    return guards[key]


def production_mcp_adapter(settings: Settings) -> McpClientAdapter:
    clients = _clients()
    if clients.current is None or clients.current.settings != settings:
        clients.retire()
        # Detect in-place changes too. The adapter separately fingerprints the
        # freshly resolved bearer and context headers on every session lease.
        clients.current = McpClientAdapter(settings=settings.model_copy(deep=True))
    return clients.current


async def close_production_mcp_clients() -> None:
    """Drain on each serving loop after requests finish, before loop shutdown."""
    loop = asyncio.get_running_loop()
    clients: _Clients | None = getattr(loop, _LOOP_ATTR, None)
    if clients is not None:
        clients.retire()
        await asyncio.gather(*clients.draining)
        if clients.current is None and getattr(loop, _LOOP_ATTR, None) is clients:
            delattr(loop, _LOOP_ATTR)
