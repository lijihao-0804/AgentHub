"""Exercise the MCP import transaction boundary with a real ORM identity map."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import (
    JSON,
    Column,
    MetaData,
    Table,
    UniqueConstraint,
    create_engine,
    func,
    inspect,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from packages.agent_runtime.models import AgentTool, Tool, ToolRevision
from packages.agent_runtime.publish import AgentPublishService
from packages.control_plane.models import AuditLog
from packages.control_plane.product_control_plane import tool_projection
from packages.core.errors.exceptions import AgentHubError
from packages.mcp.client import McpDiscoveryOutcome, NormalizedMcpTool
from packages.mcp.models import McpConnection
from packages.mcp.service import McpConnectionService

pytestmark = pytest.mark.asyncio


@pytest.fixture
def database():
    # Keep SQLAlchemy flush, rollback, expiry and uniqueness semantics. SQLite
    # replaces just the driver/storage; the PostgreSQL lock test stays in CI.
    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=0)
    schema = MetaData()
    for model in (McpConnection, Tool, ToolRevision, AuditLog, AgentTool):
        source = model.__table__
        Table(
            source.name,
            schema,
            *(
                Column(
                    col.name,
                    JSON if isinstance(col.type, JSONB) else col.type,
                    primary_key=col.primary_key,
                    server_default=func.now() if col.name == "created_at" else None,
                )
                for col in source.c
            ),
            *(
                UniqueConstraint(*c.columns.keys())
                for c in source.constraints
                if isinstance(c, UniqueConstraint)
            ),
        )
    schema.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _session(engine):
    return AsyncSession(sync_session_class=lambda **_: Session(engine, expire_on_commit=False))


async def _setup(engine, session):
    workspace, connection, actor = uuid4(), uuid4(), uuid4()
    ctx = SimpleNamespace(
        workspace_id=str(workspace),
        user_id=str(actor),
        request_id="import-regression",
        permissions={"tool_create", "tool_edit"},
    )
    session.add(
        McpConnection(
            id=connection,
            workspace_id=workspace,
            name="synthetic",
            endpoint_url="https://fixture.invalid/mcp",
            auth_type="NONE",
            enabled=True,
            created_by=actor,
        )
    )
    await session.commit()

    async def discover(*_):
        assert not session.in_transaction()
        assert engine.pool.checkedout() == 0
        return McpDiscoveryOutcome(
            (NormalizedMcpTool("lookup", None, "fixture", {"type": "object"}, None, None),)
        )

    service = McpConnectionService(
        settings=SimpleNamespace(mcp_connection_qps=0),
        adapter=SimpleNamespace(discover_tools=discover),
    )

    async def import_named(name):
        return await service.import_tool(
            session,
            ctx,
            connection,
            identity="lookup_customer",
            name=name,
            remote_tool_name="lookup",
            effect="READ",
            risk_level="LOW",
            approval_policy="NEVER",
            timeout_seconds=30,
        )

    return service, ctx, connection, import_named


async def test_prior_import_stays_readable_and_duplicate_identity_is_rejected(database):
    async with _session(database) as session:
        service, ctx, connection, import_named = await _setup(database, session)
        first = await import_named("A")
        second = await import_named("B")
        assert not inspect(first[0]).expired_attributes
        assert not inspect(first[1]).expired_attributes
        assert first[0].id != second[0].id
        assert not session.in_transaction()
        await service.discover_tools(session, ctx, connection)
        for tool, revision in (first, second):
            assert not inspect(tool).expired_attributes
            assert not inspect(revision).expired_attributes
            assert tool_projection(tool, revision)["current_revision_id"] == revision.id
            assert tool.id == revision.tool_id
        assert first[0].id != second[0].id
        assert not session.in_transaction()
        agent = SimpleNamespace(id=uuid4(), workspace_id=first[0].workspace_id, runtime_config={})
        for tool, revision in (first, second):
            session.add(
                AgentTool(
                    workspace_id=agent.workspace_id,
                    agent_id=agent.id,
                    tool_id=tool.id,
                    tool_revision_id=revision.id,
                )
            )
        await session.commit()
        with pytest.raises(AgentHubError) as error:
            await AgentPublishService()._resolve_tools(session, ctx, agent, wiki_bound=False)
        assert (error.value.code, error.value.status_code) == ("DUPLICATE_TOOL_IDENTITY", 422)


@pytest.mark.parametrize("changed", [False, True])
async def test_conflict_never_creates_a_partial_import_or_invalidates_prior_result(
    database, changed
):
    async with _session(database) as session:
        service, _, connection, import_named = await _setup(database, session)
        tool, revision = await import_named("A")
        if changed:
            original = service.adapter.discover_tools

            async def disable_during_discovery(*args):
                outcome = await original(*args)
                with database.begin() as other:
                    other.execute(
                        update(McpConnection)
                        .where(McpConnection.id == connection)
                        .values(enabled=False)
                    )
                return outcome

            service.adapter.discover_tools = disable_during_discovery
        with pytest.raises(AgentHubError) as error:
            await import_named("B" if changed else "A")
        assert error.value.status_code == 409
        assert error.value.code == ("MCP_IMPORT_CONFLICT" if changed else "TOOL_CREATE_FAILED")
        assert not inspect(tool).expired_attributes and not inspect(revision).expired_attributes
        assert tool.id == revision.tool_id
        assert not session.in_transaction()
        for model in (Tool, ToolRevision, AuditLog):
            assert await session.scalar(select(func.count()).select_from(model)) == 1
