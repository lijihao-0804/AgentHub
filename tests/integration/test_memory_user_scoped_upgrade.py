"""Real PostgreSQL integration tests for per-user memory isolation and conflict superseding."""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from packages.agent_runtime.models import Agent
from packages.control_plane.models import Organization, OrganizationMembership, User, Workspace
from packages.core.config.settings import get_settings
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
from packages.model_gateway.models import ModelProfile, ProviderCredential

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


def _upgrade_schema(database_url: str) -> None:
    alembic_ini = Path(__file__).resolve().parents[2] / "alembic.ini"
    cfg = Config(str(alembic_ini))
    previous = os.environ.get("AGENTHUB_DATABASE_URL")
    os.environ["AGENTHUB_DATABASE_URL"] = database_url
    get_settings.cache_clear()
    try:
        command.upgrade(cfg, "head")
    finally:
        if previous is None:
            os.environ.pop("AGENTHUB_DATABASE_URL", None)
        else:
            os.environ["AGENTHUB_DATABASE_URL"] = previous
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_per_user_isolation_manual_create_and_auto_supersede_in_postgres() -> None:
    assert TEST_DB_URL is not None
    _upgrade_schema(TEST_DB_URL)
    engine = create_async_engine(TEST_DB_URL)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    email_a = f"a-{uuid4().hex[:8]}@example.test"
    email_b = f"b-{uuid4().hex[:8]}@example.test"

    async with factory() as session:
        user_a_row = User(email=email_a, normalized_email=email_a, password_hash="not-used")
        user_b_row = User(email=email_b, normalized_email=email_b, password_hash="not-used")
        session.add_all([user_a_row, user_b_row])
        await session.flush()
        user_a = user_a_row.id
        user_b = user_b_row.id

        organization = Organization(name="Memory Upgrade Org", created_by=user_a)
        session.add(organization)
        await session.flush()
        org_id = organization.id

        session.add_all(
            [
                OrganizationMembership(organization_id=org_id, user_id=user_a, role="OWNER"),
                OrganizationMembership(organization_id=org_id, user_id=user_b, role="MEMBER"),
            ]
        )
        workspace = Workspace(organization_id=org_id, name="Memory Upgrade WS")
        session.add(workspace)
        await session.flush()
        ws_id = workspace.id

        credential = ProviderCredential(
            workspace_id=ws_id,
            provider="fake",
            name="memory-upgrade-cred",
            secret="not-used",
        )
        session.add(credential)
        await session.flush()

        profile = ModelProfile(
            workspace_id=ws_id,
            provider_credential_id=credential.id,
            model="fake-model",
            temperature=Decimal("0"),
            max_tokens=128,
            timeout_seconds=Decimal("5"),
            capabilities={"tool_calling": True},
        )
        session.add(profile)
        await session.flush()

        agent = Agent(
            workspace_id=ws_id,
            name="memory-upgrade-agent",
            system_prompt="test",
            model_profile_id=profile.id,
        )
        session.add(agent)
        await session.commit()
        agent_id = agent.id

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

        # Implicit FACT conflict ("Beijing -> Shanghai") via supersedes_id
        beijing_ids = await store.record(
            workspace_id=ws_id,
            agent_id=agent_id,
            thread_id=None,
            source_run_id=None,
            owner_user_id=user_a,
            candidates=(
                MemoryCandidate(content="User currently lives in Beijing.", kind="FACT"),
            ),
        )
        assert len(beijing_ids) == 1
        beijing_id = beijing_ids[0]

        shanghai_ids = await store.record(
            workspace_id=ws_id,
            agent_id=agent_id,
            thread_id=None,
            source_run_id=None,
            owner_user_id=user_a,
            candidates=(
                MemoryCandidate(
                    content="User relocated to Shanghai permanently.",
                    kind="FACT",
                    supersedes_id=beijing_id,
                ),
            ),
        )
        assert len(shanghai_ids) == 1
        shanghai_id = shanghai_ids[0]

        async with factory() as session:
            beijing_row = await session.scalar(
                select(WorkspaceMemory).where(WorkspaceMemory.id == beijing_id)
            )
            assert beijing_row is not None
            assert beijing_row.status == SUPERSEDED
            assert beijing_row.superseded_by_id == shanghai_id

        # Cross-user supersedes_id attack must NOT affect User A's memory
        await store.record(
            workspace_id=ws_id,
            agent_id=agent_id,
            thread_id=None,
            source_run_id=None,
            owner_user_id=user_b,
            candidates=(
                MemoryCandidate(
                    content="User B lives in Shenzhen now.",
                    kind="FACT",
                    supersedes_id=shanghai_id,
                ),
            ),
        )
        async with factory() as session:
            shanghai_row = await session.scalar(
                select(WorkspaceMemory).where(WorkspaceMemory.id == shanghai_id)
            )
            assert shanghai_row is not None
            assert shanghai_row.status == ACTIVE
    finally:
        await engine.dispose()
