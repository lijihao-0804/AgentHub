"""Model-only compensation around the shared Redis admission protocol.

Keep the normal admission (including its heartbeat, guard and shutdown registry).
Only an acknowledged, still-owned debit can be undone, and only before handing
the attempt to the adapter. No writes on uncertain replies or expired ownership.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from packages.core.http.quota import _TAKE, QuotaError, RedisWorkspaceAdmission, WorkspaceLease
from packages.core.redis_guard import REDIS_PRIMARY_GUARD

logger = logging.getLogger(__name__)

# Redis freezes TIME during a script. A date change *before* admission has a
# dedicated no-write reply. Do not retry -1 (guard/clock/ownership failure).
_MODEL_TAKE = (
    """
local sec = tonumber(redis.call('TIME')[1])
if math.floor(sec/86400) ~= tonumber(ARGV[9]) then return -2 end
local function take()
"""
    + _TAKE
    + """
end
local result = take()
if result ~= 0 then return result end
return {0,sec}
"""
)

# Use the original UTC keys and exact second, even if a renewal has changed
# the lease score. Never decrement another request's recycled ring bucket.
_UNDO = """
local leases, rate, spend = KEYS[1], KEYS[2], KEYS[3]
local id, sec, tokens, cost = ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])
local d,m = 'd'..ARGV[5], 'm'..ARGV[6]
local user_rate, user_cost = ARGV[7]=='1', ARGV[8]=='1'
local expiry = redis.call('ZSCORE',leases,id)
local now = redis.call('TIME')
if not expiry or tonumber(expiry) <= tonumber(now[1])*1000+math.floor(now[2]/1000) then
    return 0
end
local i = sec % 61
local function same(key)
    return tonumber(redis.call('HGET',key,i)) == sec
end
local function enough(key,field,amount)
    return tonumber(redis.call('HGET',key,field) or '0') >= amount
end
if not enough(spend,d,cost) or not enough(spend,m,cost) then return 0 end
local current = same(rate)
local personal = user_rate and same(KEYS[5])
if current and (not enough(rate,'r'..i,1) or not enough(rate,'t'..i,tokens)) then return 0 end
if personal and not enough(KEYS[5],'r'..i,1) then return 0 end
if user_cost and tonumber(redis.call('GET',KEYS[6]) or '0') < cost then return 0 end
if redis.call('ZREM',leases,id) ~= 1 then return 0 end
redis.call('HINCRBY',spend,d,'-'..ARGV[4])
redis.call('HINCRBY',spend,m,'-'..ARGV[4])
if current then
    redis.call('HINCRBY',rate,'r'..i,-1)
    redis.call('HINCRBY',rate,'t'..i,'-'..ARGV[3])
end
if personal then redis.call('HINCRBY',KEYS[5],'r'..i,-1) end
if user_cost and redis.call('DECRBY',KEYS[6],ARGV[4]) == 0 then redis.call('DEL',KEYS[6]) end
return 1
"""


@dataclass
class DispatchState:
    started: bool = False


class _ModelDebit:
    """Per-admission Redis interface. Never modify the shared client or its policy."""

    def __init__(self, admission: RedisWorkspaceAdmission):
        self.client = admission.redis
        self.guard = REDIS_PRIMARY_GUARD if admission.guarded else ""
        self.time = self.client.time
        self.zrem = self.client.zrem
        self.rollover = False
        self.receipt = None

    async def eval(self, script, n, *args):
        if script != self.guard + _TAKE:
            return await self.client.eval(script, n, *args)  # heartbeat
        keys, params = args[:n], args[n:]
        if len(params) not in (13, 15) or params[12] != "new":
            raise QuotaError()
        result = await self.client.eval(self.guard + _MODEL_TAKE, n, *args)
        if isinstance(result, (tuple, list)) and len(result) == 2:
            status, second = result
            if (
                type(status) is not int
                or status != 0
                or type(second) is not int
                or second // 86400 != params[8]
            ):
                raise QuotaError()
            lease, _, _, _, tokens, _, cost, _, day, month, *_ = params
            user_rpm, user_daily = params[13:] or (0, 0)
            self.receipt = (
                n,
                *keys,
                lease,
                second,
                tokens,
                cost,
                day,
                month,
                int(user_rpm > 0),
                int(user_daily > 0),
            )
            return 0
        self.rollover = type(result) is int and result == -2
        return result

    async def undo(self, timeout: float) -> None:
        if self.receipt is None:
            return
        try:
            async with asyncio.timeout(timeout):
                if await self.client.eval(self.guard + _UNDO, *self.receipt) == 1:
                    return
        except Exception:
            pass
        # Keep the original refusal. Never repeat a send or a debit on lost replies.
        logger.warning("model_pre_dispatch_quota_compensation_unconfirmed")


@asynccontextmanager
async def model_admission(
    admission: RedisWorkspaceAdmission, context, tokens: int, micros: int, state: DispatchState
) -> AsyncIterator[WorkspaceLease]:
    # A shallow copy shares the active-lease registry. Its closed flag is a
    # snapshot, so check the owning admission again before yielding.
    local = copy.copy(admission)
    debit = _ModelDebit(admission)
    local.redis = debit
    async with AsyncExitStack() as stack:
        for attempt in range(2):
            try:
                slot = await stack.enter_async_context(
                    local.admit(context, tokens=tokens, micros=micros)
                )
                break
            except QuotaError:
                if attempt or not debit.rollover or admission._closed:
                    raise
                debit.rollover = False
        try:
            if admission._closed:
                raise QuotaError()
            yield slot
        except asyncio.CancelledError:
            if slot.deadline != 0:
                raise
            # Distinguish a revoked lease from caller cancellation. An active
            # pull and a stream resumed after lease loss have the same outcome.
            raise QuotaError() from None
        finally:
            if not state.started:
                # A successful undo removes the lease. A concurrent renewal
                # must not cancel the caller while the Redis reply is in transit.
                slot.owner = None
                await debit.undo(min(admission.lease_ms / 3000, 2))
