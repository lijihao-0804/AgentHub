"""Bound per-process password work and short-lived authentication counters."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Lock
from time import monotonic

from packages.core.errors.exceptions import AgentHubError

_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agenthub-password")
_CAPACITY = BoundedSemaphore(4)


def throttled() -> AgentHubError:
    return AgentHubError(
        "AUTH_RATE_LIMITED",
        "Too many requests. Try again later.",
        429,
        headers={"Retry-After": "60"},
    )


async def password_work[**P, T](fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    if not _CAPACITY.acquire(blocking=False):
        raise throttled()
    try:
        future = _POOL.submit(fn, *args, **kwargs)
    except BaseException:
        _CAPACITY.release()
        raise
    # A cancelled HTTP request does not stop an already running Argon2 job.
    future.add_done_callback(lambda _: _CAPACITY.release())
    return await asyncio.wrap_future(future)


class MinuteBudget:
    """Bound the key count as well as the event rate. No raw credentials in keys."""

    def __init__(self, max_keys: int = 4096) -> None:
        self._lock = Lock()
        self._max_keys = max_keys
        self._counts: dict[Hashable, int] = {}
        self._minute = -1

    def allow(self, key: Hashable, limit: int) -> bool:
        with self._lock:
            minute = int(monotonic() // 60)
            if self._minute != minute:
                self._minute = minute
                self._counts.clear()
            count = self._counts.get(key, 0)
            if count >= limit or (not count and len(self._counts) >= self._max_keys):
                return False
            self._counts[key] = count + 1
            return True
