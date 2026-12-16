"""Real PostgreSQL integration tests for per-user memory isolation and conflict superseding."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from packages.agent_runtime.models import Agent
from packages.control_plane.models import Organization, User, Workspace
from packages.core.database import Base
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.memory.contracts import MemoryCandidate
from packages.memory.models import WorkspaceMemory
from packages.memory.service import MemoryAdminService
from packages.memory.store import ACTIVE, SUPERSEDED, SqlAlchemyMemoryStore

TEST_DB_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DB_URL, reason="AGENTHUB_TEST_DATABASE_URL not set"),
]


def _ctx(
    *, org_id: str, workspace_id: str, user_id: str, perms: set[str] | None = None
) -> WorkspaceExecutionContext:
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(
                request_id="req-int-1",
                trace_id="trace-int-1",
                user_id=user_id,
            ),
            organization_id=org_id,
            org_role="ORG_MEMBER",
        ),
        workspace_id=workspace_id,
        workspace_role="WORKSPACE_DEVELOPER",
        permissions=frozenset(perms if perms is not None else {"agent_run"}),
    )


@pytest.mark.asyncio
async def test_per_user_isolation_manual_create_and_auto_supersede_in_postgres() -> None:
    assert TEST_DB_URL is not None
    engine = create_async_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    org_id = uuid4()
    ws_id = uuid4()
    agent_id = uuid4()
    user_a = uuid4()
    user_b = uuid4()

    async with factory() as session:
        session.add_all(
            [
                User(
                    id=user_a,
                    email=f"a-{user_a.hex[:8]}@example.com",
                    password_hash="hash",
                    display_name="User A",
                ),
                User(
                    id=user_b,
                    email=f"b-{user_b.hex[:8]}@example.com",
                    password_hash="hash",
                    display_name="User B",
                ),
                Organization(id=org_id, name="Test Org", slug=f"org-{org_id.hex[:8]}"),
                Workspace(
                    id=ws_id,
                    organization_id=org_id,
                    name="Test WS",
                    slug=f"ws-{ws_id.hex[:8]}",
                ),
                Agent(
                    id=agent_id,
                    workspace_id=ws_id,
                    name="Test Agent",
                    slug=f"agent-{agent_id.hex[:8]}",
                    created_by=user_a,
                ),
            ]
        )
        await session.commit()

    service = MemoryAdminService()
    ctx_a = _ctx(org_id=str(org_id), workspace_id=str(ws_id), user_id=str(user_a))
    ctx_b = _ctx(org_id=str(org_id), workspace_id=str(ws_id), user_id=str(user_b))

    try:
        async with factory() as session:
            # User A creates a personal preference
            mem_a1 = await service.create(
                session,
                ctx_a,
                agent_id=agent_id,
                content="Default deployment region is us-east-1 for staging pipelines.",
                kind="PREFERENCE",
            )
            assert mem_a1.owner_user_id == user_a
            assert mem_a1.status == ACTIVE

            # User B cannot see User A's memory on the same agent
            page_b = await service.list_for_agent(session, ctx_b, agent_id=agent_id)
            assert page_b.total == 0

            # User B cannot invalidate User A's memory
            with pytest.raises(AgentHubError) as exc:
                await service.invalidate(session, ctx_b, agent_id=agent_id, memory_id=mem_a1.id)
            assert exc.value.status_code == 404

            # User A updates preference via replacement cue -> old memory auto-SUPERSEDED
            mem_a2 = await service.create(
                session,
                ctx_a,
                agent_id=agent_id,
                content="Switch to eu-west-1 instead of us-east-1 for staging pipelines.",
                kind="PREFERENCE",
            )
            assert mem_a2.status == ACTIVE
            refreshed_a1 = await session.scalar(
                select(WorkspaceMemory).where(WorkspaceMemory.id == mem_a1.id)
            )
            assert refreshed_a1 is not None
            assert refreshed_a1.status == SUPERSEDED
            assert refreshed_a1.superseded_by_id == mem_a2.id

        # Store-level record() also isolates per user and supersedes conflicts
        store = SqlAlchemyMemoryStore(factory)
        created_b = await store.record(
            workspace_id=ws_id,
            agent_id=agent_id,
            thread_id=None,
            source_run_id=None,
            owner_user_id=user_b,
            candidates=(
                MemoryCandidate(
                    content="Prefer detailed Japanese explanations for code reviews.",
                    kind="PREFERENCE",
                ),
            ),
        )
        assert len(created_b) == 1

        selected_a = await store.select(
            workspace_id=ws_id,
            agent_id=agent_id,
            query="staging pipelines",
            limit=10,
            owner_user_id=user_a,
        )
        assert [m.id for m in selected_a] == [mem_a2.id]

        selected_b = await store.select(
            workspace_id=ws_id,
            agent_id=agent_id,
            query="Japanese code reviews",
            limit=10,
            owner_user_id=user_b,
        )
        assert [m.id for m in selected_b] == [created_b[0]]
    finally:
        await engine.dispose()
