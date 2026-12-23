"""Overlap best-effort, public-origin warmup with dedicated Coach startup and binding."""

import asyncio
from contextvars import Context

from packages.model_gateway.adapters.common.transport import preconnect_deepseek


class CoachConnections:
    """An optional hint. Never share the caller's authentication or trace context."""

    def __init__(self) -> None:
        self._task: asyncio.Task[bool] | None = None
        self._closed = False

    def prepare(self) -> None:
        if self._closed or (self._task is not None and not self._task.done()):
            return
        # The transport owns the per-loop cooldown and checks existing pool leases.
        self._task = asyncio.create_task(preconnect_deepseek(), context=Context())

    async def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
