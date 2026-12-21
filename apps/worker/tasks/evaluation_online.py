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


async def _page(tenant, cache, workspace):
    key = f"{PREFIX}:{workspace}"
    position = await cache.get(key)
    if position == "done":
        return
    with verified_workspace_scope(workspace):
        async with tenant() as session:
            cursor = await reconcile(session, workspace, after=_cursor(position))
    if cursor is None:
        # Don't rescan the full lookback on every tick in quiet workspaces.
        await cache.set(key, "done", ex=300)
    else:
        start, run, policy = cursor
        await cache.set(key, f"{start.isoformat()}|{run}|{policy}", ex=86400)


async def _round(tenant, discovery, cache):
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
        await cache.set(key, str(workspace), ex=86400)
        try:
            await _page(tenant, cache, workspace)
        except Exception:
            failed += 1
        if monotonic() >= deadline:
            break
    else:
        if len(workspaces) <= WORKSPACES:
            await cache.delete(key)
    if failed:
        _logger.warning("Online reconciliation deferred workspace count=%d", failed)
        raise RuntimeError("Online reconciliation incomplete")


async def sweep(tenant, *, discovery=None):
    async with redis.from_url(
        get_settings().redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=3
    ) as cache:
        lock = cache.lock(f"{PREFIX}:lock", timeout=120, blocking=False)
        if not await lock.acquire():
            return
        try:
            # Leave headroom for cancellation/rollback before lease expiry.
            async with asyncio.timeout(90):
                await _round(tenant, discovery or tenant, cache)
        finally:
            await lock.release()


@celery_app.task(name=TASK, ignore_result=True)
def reconcile_online_samples() -> None:
    try:
        run_in_worker_runtime(sweep)
    except Exception:
        # SQL and transport exceptions can carry payloads or connection details.
        raise RuntimeError("Online reconciliation failed") from None
