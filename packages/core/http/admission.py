"""In-process O(1) zero-IO admission backpressure controller for API routes.

When the API process is saturated, excess run-creation and streaming requests
must be shed in O(1) memory before touching PostgreSQL or Redis. Shedding at
the HTTP boundary preserves the DB connection pool and event-loop headroom for
in-flight runs and co-located read-only endpoints.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal

from packages.core.errors.exceptions import AgentHubError


class AdmissionRejectedError(AgentHubError):
    """Raised when the in-process admission controller sheds an excess request."""

    def __init__(
        self,
        *,
        reason: Literal["queue_full", "queue_timeout"],
        retry_after_seconds: int = 1,
    ) -> None:
        self.reason = reason
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        message = (
            "The server is currently at capacity; please retry shortly."
            if reason == "queue_full"
            else "The request waited too long for an execution slot; please retry shortly."
        )
        super().__init__(
            "RATE_LIMITED",
            message,
            429,
            headers={"Retry-After": str(self.retry_after_seconds)},
        )


@dataclass(frozen=True)
class AdmissionSnapshot:
    """Point-in-time counters for observability and benchmarking."""

    inflight: int
    waiting: int
    accepted: int
    rejected_queue_full: int
    rejected_timeout: int
    max_inflight: int
    max_queue_depth: int
    queue_timeout_ms: int


class AdmissionLease:
    """Single admitted execution slot; release is idempotent."""

    def __init__(self, controller: InProcessAdmissionController) -> None:
        self._controller = controller
        self._released = False
        self._detached = False

    @property
    def released(self) -> bool:
        return self._released

    @property
    def detached(self) -> bool:
        return self._detached

    def detach(self) -> None:
        """Transfer release ownership (e.g. to a StreamingResponse generator)."""
        self._detached = True

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._controller._release_slot()


class InProcessAdmissionController:
    """Bounded concurrency + bounded wait-queue admission controller with zero IO."""

    def __init__(
        self,
        *,
        max_inflight: int = 32,
        max_queue_depth: int = 64,
        queue_timeout_ms: int = 500,
        retry_after_seconds: int = 1,
    ) -> None:
        if max_inflight < 1:
            raise ValueError("max_inflight must be >= 1")
        if max_queue_depth < 0:
            raise ValueError("max_queue_depth must be >= 0")
        if queue_timeout_ms <= 0:
            raise ValueError("queue_timeout_ms must be > 0")
        self.max_inflight = max_inflight
        self.max_queue_depth = max_queue_depth
        self.queue_timeout_ms = queue_timeout_ms
        self.retry_after_seconds = max(1, int(retry_after_seconds))

        self._semaphore = asyncio.Semaphore(max_inflight)
        self._inflight = 0
        self._waiting = 0
        self._accepted = 0
        self._rejected_queue_full = 0
        self._rejected_timeout = 0

    def snapshot(self) -> AdmissionSnapshot:
        return AdmissionSnapshot(
            inflight=self._inflight,
            waiting=self._waiting,
            accepted=self._accepted,
            rejected_queue_full=self._rejected_queue_full,
            rejected_timeout=self._rejected_timeout,
            max_inflight=self.max_inflight,
            max_queue_depth=self.max_queue_depth,
            queue_timeout_ms=self.queue_timeout_ms,
        )

    def _release_slot(self) -> None:
        self._inflight = max(0, self._inflight - 1)
        self._semaphore.release()

    async def acquire(self) -> AdmissionLease:
        """Acquire an execution slot or raise ``AdmissionRejectedError`` (HTTP 429)."""
        # Fast O(1) path when capacity is available and nobody is queued ahead.
        if self._inflight < self.max_inflight and self._waiting == 0:
            await self._semaphore.acquire()
            self._inflight += 1
            self._accepted += 1
            return AdmissionLease(self)

        # Bounded queue check: fail immediately with zero IO when queue is full.
        if self._waiting >= self.max_queue_depth:
            self._rejected_queue_full += 1
            raise AdmissionRejectedError(
                reason="queue_full",
                retry_after_seconds=self.retry_after_seconds,
            )

        self._waiting += 1
        try:
            # Keep the waiter in this task so that Semaphore restores a grant
            # if cancellation races with a wakeup. No orphaned wait_for task.
            async with asyncio.timeout(self.queue_timeout_ms / 1000.0):
                await self._semaphore.acquire()
        except TimeoutError:
            self._rejected_timeout += 1
            raise AdmissionRejectedError(
                reason="queue_timeout",
                retry_after_seconds=self.retry_after_seconds,
            ) from None
        finally:
            self._waiting -= 1

        self._inflight += 1
        self._accepted += 1
        return AdmissionLease(self)

    @asynccontextmanager
    async def admit(self) -> AsyncIterator[AdmissionLease]:
        lease = await self.acquire()
        try:
            yield lease
        finally:
            if not lease.detached:
                lease.release()


__all__ = [
    "AdmissionLease",
    "AdmissionRejectedError",
    "AdmissionSnapshot",
    "InProcessAdmissionController",
]
