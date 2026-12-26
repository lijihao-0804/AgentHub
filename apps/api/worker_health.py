"""Read-only broker probes. Never inspect messages or request redelivery."""

import asyncio
from time import time

from kombu.transport.redis import Channel

from apps.worker.health import HEARTBEAT_TTL, heartbeat_key
from packages.core.config.settings import Settings


async def _backlog(client, queue):
    # The default Kombu Redis transport splits one queue across priority lists.
    pipe = client.pipeline(transaction=False)
    for priority in Channel.priority_steps:
        pipe.llen(f"{queue}{Channel.sep}{priority}" if priority else queue)
    depths = await pipe.execute()
    if len(depths) != len(Channel.priority_steps) or any(
        type(depth) is not int or depth < 0 for depth in depths
    ):
        return "unknown"
    return "pending" if any(depths) else "empty"


async def _consumer(client, queue):
    ttl = await client.ttl(heartbeat_key(queue))
    return "healthy" if type(ttl) is int and 0 <= ttl <= HEARTBEAT_TTL else "degraded"


async def _delivery(client):
    # Kombu's unacked index is broker-wide, not per queue. Observe both
    # structures atomically. Expiry is evidence to reconcile, not retry authority.
    pipe = client.pipeline(transaction=True)
    pipe.hlen(Channel.unacked_key)
    pipe.zcard(Channel.unacked_index_key)
    pipe.zcount(Channel.unacked_index_key, "-inf", time() - Channel.visibility_timeout)
    pending, indexed, overdue = await pipe.execute()
    if any(type(n) is not int or n < 0 for n in (pending, indexed, overdue)):
        return "unknown"
    if pending != indexed or overdue > pending:
        return "inconsistent"
    if overdue:
        return "reconcile_required"
    return "in_flight" if pending else "clear"


async def _bounded(probe, timeout):
    try:
        async with asyncio.timeout(timeout):
            return await probe
    except Exception:
        return "unknown"


async def probe_queue(client, settings: Settings) -> dict[str, str]:
    disabled = not settings.redis_url.strip() or (settings.testing and client is None)
    if disabled or client is None:
        state = "disabled" if disabled else "unknown"
        return dict.fromkeys(("queue", "backlog", "worker", "broker_delivery"), state)
    queue = settings.test_queue if settings.testing and settings.test_queue else "celery"
    timeout = settings.ready_timeout_ms / 1000
    backlog, worker, delivery = await asyncio.gather(
        _bounded(_backlog(client, queue), timeout),
        _bounded(_consumer(client, queue), timeout),
        _bounded(_delivery(client), timeout),
    )
    return {
        "queue": "degraded" if backlog == "unknown" else "healthy",
        "backlog": backlog,
        "worker": worker,
        "broker_delivery": delivery,
    }
