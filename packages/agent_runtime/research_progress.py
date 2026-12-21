"""Wake promptly on a committed Run transition. Never trust bus payloads."""

import asyncio
import logging
from uuid import uuid4

from packages.agent_runtime.event_wakeup import DEFAULT_WAKEUP_FALLBACK_SECONDS
from packages.agent_runtime.events import AgentEventType

logger = logging.getLogger(__name__)


def progress_sink(graph):
    delegation = uuid4().hex
    emit = getattr(graph, "_emit", None)
    if emit is None:
        return None
    # Keep sibling commits in sequence order. A follower can advance its
    # cursor as soon as it receives the Redis notification for a later slot.
    lock = asyncio.Lock()

    async def progress(slot, status):
        async with lock:
            await emit(
                AgentEventType.SUBAGENT_PROGRESS,
                {"delegation_id": delegation, "slot": slot, "status": status},
            )

    return progress


async def watch_parent(graph, cancelled: asyncio.Event):
    async def follow(subscription):
        while not cancelled.is_set():
            if await graph._stop_if_requested() is not None:
                return
            if subscription is None:
                await asyncio.sleep(0.5)
            else:
                await subscription.wait(timeout_seconds=DEFAULT_WAKEUP_FALLBACK_SECONDS)

    try:
        bus = getattr(graph.service, "event_wakeup", None)
        if bus is not None:
            try:
                async with bus.subscribe(graph.run.id) as subscription:
                    # Read after subscribing to close the initial lost-wakeup window.
                    await follow(subscription)
                    return
            except Exception:
                logger.warning("subagent_wakeup_unavailable")
        await follow(None)
    finally:
        cancelled.set()
