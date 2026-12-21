"""Periodic MEM-05 governance for idle owners. Disabled by default.

Set AGENTHUB_MEMORY_GOVERNANCE_WORKSPACES to a JSON array of workspace UUIDs
on both Beat and workers. Restart both processes. Every 15 minutes each opted-in
workspace visits at most AGENTHUB_MEMORY_GOVERNANCE_BATCH_SIZE owner scopes
(default 50, range 1..100). An agent's shared scope and each private user are
independent. Remove the UUID from both lists to stop future visits.

The broker Redis holds only an expiring per-workspace position (agent UUID and
optional owner UUID). Losing it restarts the scan. No memory content, model
calls or schema setup are involved. The existing store decides stale and
overflow victims within each complete active set and records soft archival.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from uuid import UUID

from redis import asyncio as redis_asyncio
from sqlalchemy import and_, or_, select

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from packages.core.config.settings import get_settings
from packages.memory.models import WorkspaceMemory
from packages.memory.store import ACTIVE, SqlAlchemyMemoryStore

logger = logging.getLogger(__name__)

# Claim before processing so a busy, failing or interrupted owner cannot pin
# the scan. Competing workers cannot rewind another worker's position.
_ADVANCE = """
if (redis.call('GET',KEYS[1]) or '') ~= ARGV[1] then return 0 end
if ARGV[2] == '' then
    redis.call('DEL',KEYS[1])
else
    redis.call('SET',KEYS[1],ARGV[2],'EX',604800)
end
return 1
"""


def _owner_page(workspace_id: UUID, cursor: str, limit: int):
    agent = WorkspaceMemory.agent_id
    owner = WorkspaceMemory.owner_user_id
    query = select(agent, owner).where(
        WorkspaceMemory.workspace_id == workspace_id, WorkspaceMemory.status == ACTIVE
    )
    if cursor:
        agent_hex, user_hex = cursor.split(":")
        last_agent = UUID(agent_hex)
        later_owner = owner > UUID(user_hex) if user_hex else owner.is_not(None)
        query = query.where(or_(agent > last_agent, and_(agent == last_agent, later_owner)))
    return query.distinct().order_by(agent, owner.nulls_first()).limit(limit + 1)


async def _govern_owner(factory, workspace_id: UUID, agent_id: UUID, owner_user_id: UUID | None):
    @asynccontextmanager
    async def locked_session():
        async with factory() as session:
            # Never let a stale read overwrite a human invalidation or recent
            # touch. Skip the entire busy scope, never rank a partial set.
            await session.execute(
                select(WorkspaceMemory.id)
                .where(
                    WorkspaceMemory.workspace_id == workspace_id,
                    WorkspaceMemory.agent_id == agent_id,
                    WorkspaceMemory.owner_user_id == owner_user_id,
                    WorkspaceMemory.status == ACTIVE,
                )
                .order_by(WorkspaceMemory.id)
                .with_for_update(nowait=True)
            )
            yield session

    return await SqlAlchemyMemoryStore(locked_session).govern_active_memories(
        workspace_id=workspace_id, agent_id=agent_id, owner_user_id=owner_user_id
    )


async def govern_page(factory, redis, workspace_id: UUID, *, limit: int) -> int:
    if not 1 <= limit <= 100:
        raise ValueError("Invalid memory governance batch size")
    key = f"agenthub:memory-governance:v1:{workspace_id.hex}"
    cursor = await redis.get(key) or ""
    async with factory() as session:
        rows = (await session.execute(_owner_page(workspace_id, cursor, limit))).all()
    next_cursor = ""
    if len(rows) > limit:
        agent, owner = rows[limit - 1]
        next_cursor = f"{agent.hex}:{owner.hex if owner is not None else ''}"
    if await redis.eval(_ADVANCE, 1, key, cursor, next_cursor) != 1:
        return 0

    archived = 0
    failed = 0
    for agent, owner in rows[:limit]:
        try:
            async with asyncio.timeout(5):
                archived += await _govern_owner(factory, workspace_id, agent, owner)
        except Exception:
            # No memory contents, database exceptions or owner IDs in logs.
            failed += 1
    if failed:
        logger.warning("memory_governance_scopes_deferred count=%d", failed)
    return archived


@celery_app.task(name="agenthub.govern_workspace_memories", ignore_result=True)
def govern_workspace_memories(workspace_id: str) -> None:
    settings = get_settings()
    workspace = UUID(workspace_id)
    if workspace not in settings.memory_governance_workspaces:
        return

    async def run(factory):
        async with redis_asyncio.from_url(
            settings.redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=3
        ) as redis:
            await govern_page(
                factory, redis, workspace, limit=settings.memory_governance_batch_size
            )

    run_in_worker_runtime(run, settings=settings)
