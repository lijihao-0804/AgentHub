"""No broker arguments. Only persisted published policies establish workspace scope."""

import asyncio
import logging
from datetime import datetime
from time import monotonic
from uuid import UUID

from redis import asyncio as redis
from sqlalchemy import select

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from packages.core.config.settings import get_settings
from packages.core.workspace_rls import verified_workspace_scope
from packages.evaluation.online.models import EvaluationOnlinePolicy as Policy
from packages.evaluation.online.terminal import Cursor, reconcile

TASK = "agenthub.reconcile_online_samples"
PREFIX = "agenthub:online:reconcile:v1"
WORKSPACES = 8
_logger = logging.getLogger(__name__)


def _cursor(value: str | None) -> Cursor | None:
    if value:
        try:
            instant, run, policy = value.split("|")
            start = datetime.fromisoformat(instant)
            if start.tzinfo is not None:
                return start, UUID(run), UUID(policy)
        except ValueError:
            pass
    return None


# Cursor changes must be atomic with the ownership check. Scoring uses a
# separate database fence (unique sample key + row lock), including on replay.
_CURSOR_WRITE = """
if redis.call('get', KEYS[1]) ~= ARGV[1] then return 0 end
if tonumber(ARGV[2]) == 0 then
    redis.call('del', KEYS[2])
else
    redis.call('set', KEYS[2], ARGV[3], 'EX', ARGV[2])
end
return 1
"""


async def _advance(cache, lock, key, value="", *, ttl=0):
    token = lock.local.token
    if not token or not await cache.eval(_CURSOR_WRITE, 2, lock.name, key, token, ttl, value):
        raise _LeaseLost("Online reconciliation owner changed")


class _LeaseLost(RuntimeError):
    pass


async def _renew(lock):
    while True:
        await asyncio.sleep(30)
        if not await lock.extend(120, replace_ttl=True):
            raise _LeaseLost("Online reconciliation lease expired")


async def _page(tenant, cache, workspace, lock):
    key = f"{PREFIX}:{workspace}"
    position = await cache.get(key)
    if position == "done":
        return
    with verified_workspace_scope(workspace):
        async with tenant() as session:
            cursor = await reconcile(session, workspace, after=_cursor(position))
    if cursor is None:
        # Don't rescan the full lookback on every tick in quiet workspaces.
        await _advance(cache, lock, key, "done", ttl=300)
    else:
        start, run, policy = cursor
        await _advance(cache, lock, key, f"{start.isoformat()}|{run}|{policy}", ttl=86400)


async def _round(tenant, discovery, cache, lock):
    key = f"{PREFIX}:workspaces"
    position = await cache.get(key)
    query = (
        select(Policy.workspace_id)
        .where(Policy.status == "PUBLISHED", Policy.sample_rate_bps.between(1, 10000))
        .distinct()
        .order_by(Policy.workspace_id)
        .limit(WORKSPACES + 1)
    )
    if position:
        try:
            query = query.where(Policy.workspace_id > UUID(position))
        except ValueError:
            pass
    async with discovery() as session:
        workspaces = list(await session.scalars(query))
    deadline = monotonic() + 45
    failed = 0
    for workspace in workspaces[:WORKSPACES]:
        # Rotate before processing so one slow or failing tenant cannot pin the batch.
        await _advance(cache, lock, key, str(workspace), ttl=86400)
        try:
            await _page(tenant, cache, workspace, lock)
        except _LeaseLost:
            raise
        except Exception:
            failed += 1
        if monotonic() >= deadline:
            break
    else:
        if len(workspaces) <= WORKSPACES:
            await _advance(cache, lock, key)
    if failed:
        _logger.warning("Online reconciliation deferred workspace count=%d", failed)
        raise RuntimeError("Online reconciliation incomplete")


async def sweep(tenant, *, discovery=None):
    async with redis.from_url(
        get_settings().redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=3
    ) as cache:
        lock = cache.lock(f"{PREFIX}:lock", timeout=120, blocking=False, thread_local=False)
        if not await lock.acquire():
            return
        try:
            # Leave headroom for cancellation/rollback before lease expiry.
            async with asyncio.timeout(90), asyncio.TaskGroup() as tasks:
                heartbeat = tasks.create_task(_renew(lock))
                try:
                    await _round(tenant, discovery or tenant, cache, lock)
                finally:
                    heartbeat.cancel()
        finally:
            await lock.release()


@celery_app.task(name=TASK, ignore_result=True)
def reconcile_online_samples() -> None:
    try:
        run_in_worker_runtime(sweep)
    except Exception:
        # SQL and transport exceptions can carry payloads or connection details.
        raise RuntimeError("Online reconciliation failed") from None
