"""Atomic per-workspace Redis admission. Cost is charged at reservation time in UTC."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from redis.asyncio import Redis

from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.core.redis_guard import REDIS_PRIMARY_GUARD

_PREPAY = """
if redis.call('SET', KEYS[1], '1', 'EX', 61, 'NX') then return 1 end
return 0
"""

# Keep the entire boundary second. At most 61 buckets, independent of traffic.
# Hash tags co-locate the three keys on Redis Cluster. Never reset a live
# counter on process restart, configuration reload or a lost reply.
_TAKE = """
local leases, rate, spend = KEYS[1], KEYS[2], KEYS[3]
local clock = redis.call('TIME')
local sec = tonumber(clock[1])
local now = sec * 1000 + math.floor(clock[2]/1000)
local id, ttl = ARGV[1], tonumber(ARGV[2])
if math.floor(sec/86400) ~= tonumber(ARGV[9]) then return -2 end
redis.call('ZREMRANGEBYSCORE',leases,'-inf',now)
if redis.call('ZSCORE',leases,id) then return -1 end
if redis.call('ZCARD',leases) >= tonumber(ARGV[3]) then return 1 end
-- A prepaid run is claimed once, after the database execution fence.
-- Queue delay beyond the rolling window counts as a new execution window.
if ARGV[13] == 'resume' or
   (ARGV[13] == 'claim' and redis.call('DEL',KEYS[4]) == 1) then
    redis.call('ZADD',leases,now+ttl,id)
    redis.call('PEXPIRE',leases,math.max(ttl,redis.call('PTTL',leases)))
    return 0
end
local rpm, tpm = 1, tonumber(ARGV[5])
local current = sec % 61
local nr, nt = 1, tpm
for i=0,60 do
    local row = redis.call('HMGET',rate,i,'r'..i,'t'..i)
    if row[1] and tonumber(row[1]) >= sec-60 then
        if tonumber(row[1]) > sec then return -1 end
        rpm = rpm + tonumber(row[2])
        tpm = tpm + tonumber(row[3])
        if i == current then nr, nt = 1 + tonumber(row[2]), tonumber(ARGV[5]) + tonumber(row[3]) end
    end
end
if rpm > tonumber(ARGV[4]) or tpm > tonumber(ARGV[6]) then return 2 end
local cost = tonumber(ARGV[7])
-- The optional model keys precede the readiness key. Check both scopes
-- before charging either. All deadlines use the same Redis UTC clock.
local user_rpm = tonumber(ARGV[14] or '0')
local user_daily = tonumber(ARGV[15] or '0')
local user_next = 1
if user_rpm > 0 then
    local used = 1
    for i=0,60 do
        local row = redis.call('HMGET',KEYS[5],i,'r'..i)
        if row[1] and tonumber(row[1]) >= sec-60 then
            if tonumber(row[1]) > sec then return -1 end
            used = used + tonumber(row[2])
            if i == current then user_next = 1 + tonumber(row[2]) end
        end
    end
    if used > user_rpm then return 2 end
end
if user_daily > 0 then
    local used = redis.call('GET',KEYS[6])
    if used and not string.match(used,'^[1-9]%d*$') then return -1 end
    if cost + tonumber(used or 0) > user_daily then return 3 end
end
if cost > 0 then
    local d, m = 'd'..ARGV[9], 'm'..ARGV[10]
    local currency = redis.call("HGET",spend,"currency")
    if currency and currency ~= ARGV[12] then return -1 end
    local totals = redis.call('HMGET',spend,d,m)
    if cost + tonumber(totals[1] or 0) > tonumber(ARGV[8]) or
       cost + tonumber(totals[2] or 0) > tonumber(ARGV[11]) then return 3 end
    redis.call("HSET",spend,"currency",ARGV[12])
    redis.call('HINCRBY',spend,d,cost)
    redis.call('HINCRBY',spend,m,cost)
    redis.call('EXPIRE',spend,2851200)
end
if user_rpm > 0 then
    redis.call('HSET',KEYS[5],current,sec,'r'..current,user_next)
    redis.call('EXPIRE',KEYS[5],62)
end
if user_daily > 0 then
    redis.call('INCRBY',KEYS[6],ARGV[7])
    redis.call('EXPIRE',KEYS[6],172800)
end
redis.call('HSET',rate,current,sec,'r'..current,nr,'t'..current,nt)
redis.call('EXPIRE',rate,62)
redis.call('ZADD',leases,now+ttl,id)
redis.call('PEXPIRE',leases,math.max(ttl,redis.call('PTTL',leases)))
return 0
"""

_RENEW = """
local clock = redis.call('TIME')
local now = tonumber(clock[1])*1000 + math.floor(clock[2]/1000)
local expiry = redis.call('ZSCORE',KEYS[1],ARGV[1])
if not expiry or tonumber(expiry) <= now then return 0 end
local ttl = tonumber(ARGV[2])
redis.call('ZADD',KEYS[1],now+ttl,ARGV[1])
redis.call('PEXPIRE',KEYS[1],math.max(ttl,redis.call('PTTL',KEYS[1])))
return 1
"""


class QuotaError(AgentHubError):
    def __init__(self, code: str = "WORKSPACE_QUOTA_UNAVAILABLE"):
        limited = code in {"RATE_LIMITED", "WORKSPACE_COST_LIMIT"}
        super().__init__(
            code,
            "Workspace admission denied.",
            429 if limited else 503,
            headers={"Retry-After": "1"} if code == "RATE_LIMITED" else None,
        )


def positive(value: int) -> bool:
    # Two operands must still add exactly in Lua binary64.
    return type(value) is int and 0 < value < 2**52


@dataclass(frozen=True)
class RunLimits:
    inflight: int
    rpm: int

    def __post_init__(self):
        if not positive(self.inflight) or not positive(self.rpm):
            raise ValueError("Invalid workspace admission limits")


@dataclass(frozen=True)
class ModelLimits(RunLimits):
    tpm: int
    daily_micros: int
    monthly_micros: int
    currency: str
    user_rpm: int | None = None
    user_daily_micros: int | None = None

    def __post_init__(self):
        super().__post_init__()
        if any(v is not None and not positive(v) for v in (self.user_rpm, self.user_daily_micros)):
            raise ValueError("Invalid principal model limits")
        if not all(positive(v) for v in (self.tpm, self.daily_micros, self.monthly_micros)):
            raise ValueError("Invalid workspace model limits")
        if len(self.currency) != 3 or not all("A" <= c <= "Z" for c in self.currency):
            raise ValueError("Invalid currency")


def workspace(context: WorkspaceExecutionContext) -> UUID:
    try:
        org = UUID(context.organization.organization_id)
        scope = UUID(context.workspace_id)
        if not org.int or not scope.int:
            raise ValueError
        return scope
    except (AttributeError, TypeError, ValueError):
        raise QuotaError("WORKSPACE_SCOPE_INVALID") from None


@dataclass
class WorkspaceLease:
    deadline: float
    owner: asyncio.Task | None
    stream_end: float | None = None

    def check(self) -> None:
        if asyncio.get_running_loop().time() >= self.deadline:
            raise QuotaError()


class RedisWorkspaceAdmission:
    """Use a dedicated non-evicting Redis. Only pass authorized execution contexts."""

    def __init__(
        self, redis: Redis, limits: RunLimits, *, lease_ms: int = 30000, guarded: bool = False
    ):
        if not positive(lease_ms) or not 300 <= lease_ms <= 86400000:
            raise ValueError("Invalid lease duration")
        self.redis = redis
        self.limits = limits
        self.lease_ms = lease_ms
        self.guarded = guarded
        self._closed = False
        self._active: dict[str, Callable[[asyncio.Task | None], Awaitable[None]]] = {}

    async def aclose(self) -> None:
        """Drain remaining leases, including streams suspended between pulls."""
        self._closed = True
        caller = asyncio.current_task()
        pending = tuple(self._active.values())
        self._active.clear()
        await asyncio.gather(*(close(caller) for close in pending))

    async def prepay(self, context: WorkspaceExecutionContext, run_id: UUID) -> None:
        """Mark a just-admitted, persisted run for a single local or worker handoff."""
        root = "ah:q1:{" + workspace(context).hex + "}:"
        key = root + "run:paid:" + run_id.hex
        try:
            async with asyncio.timeout(self.lease_ms / 3000):
                if self.guarded:
                    if (
                        await self.redis.eval(REDIS_PRIMARY_GUARD + _PREPAY, 2, key, root + "ready")
                        != 1
                    ):
                        raise QuotaError()
                elif not await self.redis.set(key, "1", ex=61, nx=True):
                    raise QuotaError()
        except Exception:
            raise QuotaError() from None

    @asynccontextmanager
    async def admit(
        self,
        context: WorkspaceExecutionContext,
        *,
        tokens: int = 0,
        micros: int = 0,
        run_id: UUID | None = None,
        resume: bool = False,
    ) -> AsyncIterator[WorkspaceLease]:
        if self._closed:
            raise QuotaError()
        limits = self.limits
        model = isinstance(limits, ModelLimits)
        if model and (run_id is not None or resume or not (positive(tokens) and positive(micros))):
            raise QuotaError()
        if not model and (tokens or micros):
            raise QuotaError()
        # Workspace UUID is globally unique. An alternate org cannot mint a fresh bucket.
        root = "ah:q1:{" + workspace(context).hex + "}:"
        prefix = root + ("model" if model else "run")
        user_prefix = None
        user_limits = ()
        if model and (limits.user_rpm or limits.user_daily_micros):
            # Only the authorized server context identifies a principal. A Coach
            # integration actor remains one actor, not one per browser subject.
            try:
                if not isinstance(context, WorkspaceExecutionContext):
                    raise ValueError
                principal = UUID(context.organization.principal.user_id)
                if not principal.int:
                    raise ValueError
            except (AttributeError, TypeError, ValueError):
                raise QuotaError("WORKSPACE_SCOPE_INVALID") from None
            user_prefix = prefix + ":user:" + principal.hex
            user_limits = (limits.user_rpm or 0, limits.user_daily_micros or 0)
        guard = REDIS_PRIMARY_GUARD if self.guarded else ""
        extra = (root + "ready",) if self.guarded else ()
        key = prefix + ":leases"
        lease = uuid4().hex
        interval = self.lease_ms / 3000
        loop = asyncio.get_running_loop()
        slot = WorkspaceLease(0, asyncio.current_task())

        async def heartbeat():
            while True:
                await asyncio.sleep(interval)
                if slot.owner is not None and slot.owner.done():
                    return
                if slot.stream_end is not None and loop.time() >= slot.stream_end:
                    return
                try:
                    slot.check()
                    started = loop.time()
                    async with asyncio.timeout(interval):
                        reply = await self.redis.eval(
                            guard + _RENEW, 1 + len(extra), key, *extra, lease, self.lease_ms
                        )
                        if type(reply) is int and reply == 1:
                            slot.deadline = started + 3 * interval
                            slot.check()
                            continue
                except Exception:
                    pass
                slot.deadline = 0
                if slot.owner is not None:
                    slot.owner.cancel("Workspace lease lost")
                return

        async def release():
            try:
                async with asyncio.timeout(min(interval, 2)):
                    await self.redis.zrem(key, lease)
            except Exception:
                logging.getLogger(__name__).warning(
                    "Workspace lease release failed; awaiting expiry"
                )

        renewal = None
        status = None
        try:
            try:
                async with asyncio.timeout(interval):
                    # -2 is returned before any write. Only that response permits a
                    # second clock read, within the same original admission timeout.
                    # Model reservations perform this bounded retry in model_admission.
                    for _day_check in range(1 if model else 2):
                        sec, _ = await self.redis.time()
                        day = sec // 86400
                        month = datetime.fromtimestamp(sec, UTC).strftime("%Y%m")
                        user_keys = (
                            (user_prefix + ":rate", f"{user_prefix}:cost:{day}")
                            if user_prefix
                            else ()
                        )
                        slot.deadline = loop.time() + 3 * interval
                        status = await self.redis.eval(
                            guard + _TAKE,
                            4 + len(user_keys) + len(extra),
                            key,
                            prefix + ":rate",
                            prefix + ":cost:" + month,
                            prefix + ":paid:" + (run_id.hex if run_id else "none"),
                            *user_keys,
                            *extra,
                            lease,
                            self.lease_ms,
                            limits.inflight,
                            limits.rpm,
                            tokens,
                            limits.tpm if model else 0,
                            micros,
                            limits.daily_micros if model else 0,
                            day,
                            month,
                            limits.monthly_micros if model else 0,
                            limits.currency if model else "",
                            "resume" if resume else ("claim" if run_id else "new"),
                            *user_limits,
                        )
                        if type(status) is not int or status != -2:
                            break
            except Exception:
                raise QuotaError() from None
            if status in (1, 2):
                raise QuotaError("RATE_LIMITED")
            if status == 3:
                raise QuotaError("WORKSPACE_COST_LIMIT")
            if type(status) is not int or status != 0:
                raise QuotaError()
            if self._closed:
                raise QuotaError()
            slot.check()
            renewal = asyncio.create_task(heartbeat())

            async def close(caller):
                renewal.cancel()
                slot.deadline = 0
                if slot.owner is not None and slot.owner is not caller:
                    slot.owner.cancel("Workspace quota shutdown")
                await release()

            self._active[lease] = close
            yield slot
        finally:
            if renewal is not None:
                renewal.cancel()
                if self._active.pop(lease, None) is not None:
                    await asyncio.shield(release())
            elif status not in (1, 2, 3):
                await asyncio.shield(release())
