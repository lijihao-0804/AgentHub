"""Atomic, rolling one-second admission shared by the API and Celery workers."""

import asyncio
from uuid import UUID, uuid4

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

RATE_LIMIT = "MCP_RATE_LIMIT"
RATE_UNAVAILABLE = "MCP_RATE_LIMIT_UNAVAILABLE"

# One key per tenant and connection. Scores are Redis time in integer microseconds.
# A random member distinguishes callers admitted in the same microsecond. A failed
# or cancelled client never refunds a slot, even if it did not see the reply.
_ADMIT = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000000 + tonumber(clock[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 1000000)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
    return 0
end
redis.call('ZADD', KEYS[1], now, ARGV[2])
redis.call('PEXPIRE', KEYS[1], 2000)
return 1
"""


class RedisRateLimit:
    """Loop-owned Redis pool. No application payloads are stored or returned."""

    def __init__(self, url: str):
        self._redis = Redis.from_url(
            url,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
            max_connections=64,
            retry=Retry(NoBackoff(), 0),
        )

    async def admit(self, workspace: UUID, connection: UUID, qps: int) -> str | None:
        key = f"agenthub:mcp:qps:v1:{workspace.hex}:{connection.hex}"
        async with asyncio.timeout(0.75):
            admitted = await self._redis.eval(_ADMIT, 1, key, qps, uuid4().hex)
        if admitted == 1:
            return None
        return RATE_LIMIT if admitted == 0 else RATE_UNAVAILABLE

    async def aclose(self) -> None:
        await self._redis.aclose()
