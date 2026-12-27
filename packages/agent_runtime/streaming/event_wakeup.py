"""Lightweight Redis Pub/Sub wakeup signals for cross-process SSE followers.

PostgreSQL ``agent_run_events`` remains the single authoritative source of
truth and disconnect-replay log. This bus transmits only a minimal wakeup ping
on ``agenthub:run_events:{run_id}`` after a durable DB commit so cross-process
SSE followers read new rows immediately instead of waiting for a 250 ms poll.

All Redis errors degrade silently: publisher failures never impact run
persistence, and subscriber failures seamlessly fall back to DB polling.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any, Protocol
from uuid import UUID

from redis import asyncio as redis_asyncio

logger = logging.getLogger(__name__)

DEFAULT_WAKEUP_FALLBACK_SECONDS = 2.0
_MAX_DRAIN_PER_WAKEUP = 64


def run_events_channel(run_id: UUID) -> str:
    return f"agenthub:run_events:{run_id}"


class WakeupDisconnectedError(RuntimeError):
    """Raised when an active wakeup subscription loses its Redis connection."""


class RunEventWakeupSubscription(Protocol):
    async def wait(self, *, timeout_seconds: float) -> bool:
        """Wait for a wakeup signal up to ``timeout_seconds``."""


class RunEventWakeupBus(Protocol):
    async def notify(self, run_id: UUID, *, sequence: int | None = None) -> bool:
        """Send a best-effort wakeup signal after durable DB commit."""

    def subscribe(self, run_id: UUID) -> Any:
        """Async context manager yielding a subscription or ``None`` if unavailable."""


class _RedisPubSubSubscription:
    def __init__(self, pubsub: Any) -> None:
        self._pubsub = pubsub

    async def wait(self, *, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + timeout_seconds
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                message = await asyncio.wait_for(
                    self._pubsub.get_message(
                        ignore_subscribe_messages=False,
                        timeout=remaining,
                    ),
                    timeout=remaining + 1.0,
                )
                if message is None:
                    return False
                if message.get("type") != "message":
                    continue
                # Coalesce any immediately buffered wakeup pings from the same burst.
                for _ in range(_MAX_DRAIN_PER_WAKEUP):
                    extra = await self._pubsub.get_message(
                        ignore_subscribe_messages=True,
                        timeout=0.0,
                    )
                    if extra is None:
                        break
                return True
        except TimeoutError:
            return False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise WakeupDisconnectedError(str(exc)) from exc


async def _close_subscription(
    client: Any, pubsub: Any | None, channel: str | None, timeout: float
) -> None:
    # UNSUBSCRIBE can open a connection (and resubscribe) during teardown.
    # Send it only after setup and skip known disconnected sockets.
    if pubsub is not None:
        if channel is not None:
            with suppress(Exception, asyncio.CancelledError):
                connection = getattr(pubsub, "connection", pubsub)
                if connection is not None and getattr(connection, "is_connected", True):
                    await asyncio.wait_for(pubsub.unsubscribe(channel), timeout=timeout)
        with suppress(Exception, asyncio.CancelledError):
            await pubsub.aclose()
    with suppress(Exception, asyncio.CancelledError):
        await client.aclose()


class RedisRunEventWakeup:
    """Best-effort Redis Pub/Sub wakeup bus backed by ``redis.asyncio``."""

    def __init__(
        self,
        redis_url: str | None,
        *,
        publish_timeout_seconds: float = 1.0,
        connect_timeout_seconds: float = 1.0,
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._redis_url = (redis_url or "").strip() or None
        self._publish_timeout_seconds = publish_timeout_seconds
        self._connect_timeout_seconds = connect_timeout_seconds
        self._client_factory = client_factory
        self._pub_client: Any | None = None
        self._pub_loop: asyncio.AbstractEventLoop | None = None

    def _new_client(self, *, socket_timeout: float | None) -> Any:
        assert self._redis_url is not None
        if self._client_factory is not None:
            return self._client_factory(self._redis_url)
        return redis_asyncio.from_url(
            self._redis_url,
            decode_responses=True,
            socket_connect_timeout=self._connect_timeout_seconds,
            socket_timeout=socket_timeout,
        )

    def _get_publisher(self) -> Any | None:
        if self._redis_url is None:
            return None
        current_loop = asyncio.get_running_loop()
        if self._pub_client is not None and self._pub_loop is current_loop:
            return self._pub_client
        self._pub_client = self._new_client(socket_timeout=self._publish_timeout_seconds)
        self._pub_loop = current_loop
        return self._pub_client

    @staticmethod
    def _idle_key(workspace_id: UUID, run_id: UUID) -> str:
        return f"agenthub:sse_idle:v1:{workspace_id.hex}:{run_id.hex}"

    async def record_idle(self, workspace_id: UUID, run_id: UUID, generation: str) -> None:
        """One opaque witness per Run, never input, user identity or owner token."""
        client = self._get_publisher()
        if client is not None:
            await asyncio.wait_for(
                client.set(self._idle_key(workspace_id, run_id), generation, ex=7200),
                timeout=self._publish_timeout_seconds,
            )

    async def read_idle(self, workspace_id: UUID, run_id: UUID) -> str | None:
        client = self._get_publisher()
        if client is None:
            return None
        value = await asyncio.wait_for(
            client.get(self._idle_key(workspace_id, run_id)),
            timeout=self._publish_timeout_seconds,
        )
        if not isinstance(value, str) or len(value) != 32 or not value.isascii():
            return None
        if any(char not in "0123456789abcdef" for char in value):
            return None
        return value

    async def notify(self, run_id: UUID, *, sequence: int | None = None) -> bool:
        client = self._get_publisher()
        if client is None:
            return False
        channel = run_events_channel(run_id)
        payload = str(sequence) if sequence is not None else "1"
        try:
            await asyncio.wait_for(
                client.publish(channel, payload),
                timeout=self._publish_timeout_seconds,
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(
                "agent_run_event_wakeup_publish_failed",
                extra={"run_id": str(run_id), "error_type": type(exc).__name__},
            )
            # Reset cached publisher so a broken connection can recover later.
            with suppress(Exception):
                await client.aclose()
            self._pub_client = None
            self._pub_loop = None
            return False

    @asynccontextmanager
    async def subscribe(self, run_id: UUID) -> AsyncIterator[RunEventWakeupSubscription | None]:
        if self._redis_url is None:
            yield None
            return
        client: Any | None = None
        pubsub: Any | None = None
        channel = run_events_channel(run_id)
        active = False
        cancellation = None
        try:
            try:
                client = self._new_client(socket_timeout=None)
                pubsub = client.pubsub()
                await asyncio.wait_for(
                    pubsub.subscribe(channel),
                    timeout=self._connect_timeout_seconds,
                )
                # Consume the initial subscribe ack before returning to the caller.
                await asyncio.wait_for(
                    pubsub.get_message(
                        ignore_subscribe_messages=False,
                        timeout=self._connect_timeout_seconds,
                    ),
                    timeout=self._connect_timeout_seconds + 0.5,
                )
            except Exception as exc:
                logger.debug(
                    "agent_run_event_wakeup_subscribe_failed",
                    extra={"run_id": str(run_id), "error_type": type(exc).__name__},
                )
            else:
                active = True
                yield _RedisPubSubSubscription(pubsub)
        except asyncio.CancelledError as exc:
            cancellation = exc
        finally:
            if client is not None:
                # Own one closer on this subscription's loop. Repeated disconnects
                # must neither interrupt it nor replace the first cancellation.
                closer = asyncio.create_task(
                    _close_subscription(
                        client, pubsub, channel if active else None, self._connect_timeout_seconds
                    )
                )
                while not closer.done():
                    try:
                        await asyncio.shield(closer)
                    except asyncio.CancelledError as exc:
                        cancellation = cancellation or exc
                if not closer.cancelled():
                    closer.result()
        if cancellation is not None:
            raise cancellation
        if not active:
            # Release failed setup before the caller starts polling.
            yield None

    async def aclose(self) -> None:
        client = self._pub_client
        self._pub_client = None
        self._pub_loop = None
        if client is not None:
            with suppress(Exception):
                await client.aclose()


__all__ = [
    "DEFAULT_WAKEUP_FALLBACK_SECONDS",
    "RedisRunEventWakeup",
    "RunEventWakeupBus",
    "RunEventWakeupSubscription",
    "WakeupDisconnectedError",
    "run_events_channel",
]
