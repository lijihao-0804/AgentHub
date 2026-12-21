"""Exercise the bounded Beat scan on real owner partitions without an extractor."""

import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from apps.worker.tasks.memory_governance import govern_page
from packages.control_plane.models import Organization, Workspace
from packages.memory.models import WorkspaceMemory
from packages.memory.store import content_hash
from tests.integration.test_long_term_memory_hardening import (
    TEST_DATABASE_URL,
    _seed_workspace,
)
from tests.integration.test_long_term_memory_hardening import db_factory as db_factory
from tests.integration.test_long_term_memory_hardening import migrated_database as migrated_database
from tests.unit.test_memory_governance_beat import Cursor

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest.mark.asyncio
async def test_idle_shared_and_private_memory_pages_are_isolated(db_factory):
    workspace, agent = await _seed_workspace(db_factory)
    other, other_agent = await _seed_workspace(db_factory)
    now = datetime.now(UTC)
    async with db_factory() as session:
        owner = await session.scalar(
            select(Organization.created_by)
            .join(Workspace, Workspace.organization_id == Organization.id)
            .where(Workspace.id == workspace)
        )
        assert owner is not None
        for label, ws, aid, user, touched in (
            ("shared", workspace, agent, None, None),
            ("private", workspace, agent, owner, None),
            ("recent", workspace, agent, owner, now),
            ("other", other, other_agent, None, None),
        ):
            session.add(
                WorkspaceMemory(
                    workspace_id=ws,
                    agent_id=aid,
                    owner_user_id=user,
                    content=label,
                    content_hash=content_hash(label),
                    created_at=now - timedelta(days=200),
                    last_used_at=touched,
                )
            )
        await session.commit()

    async def statuses():
        async with db_factory() as session:
            return dict(
                (
                    await session.execute(
                        select(WorkspaceMemory.content, WorkspaceMemory.status).where(
                            WorkspaceMemory.workspace_id.in_([workspace, other])
                        )
                    )
                ).all()
            )

    redis = Cursor()
    if port := os.getenv("PLAT04_DISPOSABLE_REDIS_PORT"):
        from redis.asyncio import Redis

        redis = Redis(host="127.0.0.1", port=int(port), decode_responses=True, socket_timeout=2)
    try:
        assert await govern_page(db_factory, redis, workspace, limit=1) == 1
        assert await statuses() == {
            "shared": "SUPERSEDED",
            "private": "ACTIVE",
            "recent": "ACTIVE",
            "other": "ACTIVE",
        }
        assert await govern_page(db_factory, redis, workspace, limit=1) == 1
        assert await govern_page(db_factory, redis, workspace, limit=1) == 0
        assert await statuses() == {
            "shared": "SUPERSEDED",
            "private": "SUPERSEDED",
            "recent": "ACTIVE",
            "other": "ACTIVE",
        }
    finally:
        if port:
            await redis.aclose()
