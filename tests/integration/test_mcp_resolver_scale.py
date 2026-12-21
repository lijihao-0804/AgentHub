"""Measure only resolver statements, after committed synthetic MCP publication."""

import os
import re
from time import perf_counter
from uuid import uuid4

import pytest
from sqlalchemy import event

from packages.agent_runtime.models import AgentVersion, Tool, ToolRevision
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.tools import runtime
from packages.tools.contracts import ToolSourceKind
from tests.integration.test_enhancement3bc_mcp_read_runtime import mcp_spec
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.support.ae6b_database_urls import require_isolated_test_database_url

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

if not TEST_DATABASE_URL or os.getenv("AGENTHUB_RESOLVER_SCALE") != "1":
    pytest.skip("requires disposable local PostgreSQL", allow_module_level=True)
url = require_isolated_test_database_url(TEST_DATABASE_URL)
if (
    url.host != "127.0.0.1"
    or not url.port
    or url.query
    or not re.fullmatch(r"resolver_test|p0_test_[0-9a-f]{32}", url.database or "")
):
    pytest.skip(
        "requires disposable resolver_test or P0 loopback database", allow_module_level=True
    )


async def publish(factory, count):
    async with factory() as session:
        base = await _seed(session, label=uuid4().hex)
        parent = base["version"]
        ws = parent.workspace_id
        connection = uuid4()
        entries = []
        for index in range(count):
            identity = f"lookup_{index}"
            spec = mcp_spec(connection, identity=identity)
            spec["mcp"]["tool_name"] = identity
            tool = Tool(id=uuid4(), workspace_id=ws, name=identity)
            revision = ToolRevision(
                id=uuid4(),
                workspace_id=ws,
                tool_id=tool.id,
                revision_number=1,
                spec=spec,
                spec_hash=canonical_json_hash(spec),
                created_by=parent.created_by,
            )
            session.add(tool)
            entries.append(
                (
                    revision,
                    {
                        "tool_revision_id": str(revision.id),
                        "tool_spec_hash": revision.spec_hash,
                        "effect": "READ",
                        "risk_level": "LOW",
                        "approval_policy": "NEVER",
                    },
                )
            )
        await session.flush()
        session.add_all([revision for revision, _ in entries])
        await session.flush()
        tools = [binding for _, binding in reversed(entries)]
        spec = {**parent.resolved_spec, "tools": [*tools, tools[0]]}
        version = AgentVersion(
            id=uuid4(),
            workspace_id=ws,
            agent_id=parent.agent_id,
            version_number=2,
            spec_schema_version=1,
            resolved_spec=spec,
            resolved_spec_hash=canonical_json_hash(spec),
            created_by=parent.created_by,
        )
        session.add(version)
        await session.commit()
        return {"workspace_id": ws, "agent_version_id": version.id}


@pytest.mark.parametrize("count", [1, 20, 100, 500])
async def test_mcp_revision_batch(db_factory, monkeypatch, count):
    binding = await publish(db_factory, count)
    statements = []
    hashes = 0

    def observe(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    def hash_spec(value):
        nonlocal hashes
        hashes += 1
        return canonical_json_hash(value)

    monkeypatch.setattr(runtime, "canonical_json_hash", hash_spec)
    expected = [f"lookup_{i}" for i in reversed(range(count))]

    async def measure(phase, sql, total_hashes):
        nonlocal hashes
        hashes = 0
        statements.clear()
        async with db_factory() as session:
            conn = await session.connection()
            event.listen(conn.sync_connection, "before_cursor_execute", observe)
            try:
                resolver = runtime.PublishedToolResolver(session)
                start = perf_counter()
                if phase == "single":
                    item = await resolver.resolve(**binding, tool_identity=expected[-1])
                    assert item.identity == expected[-1]
                elif phase == "foreign":
                    with pytest.raises(AgentHubError, match="not found"):
                        await resolver.list_definitions(**{**binding, "workspace_id": uuid4()})
                else:
                    items = await resolver.list_definitions(**binding)
                    assert [item.identity for item in items] == expected
                    assert all(item.source_kind is ToolSourceKind.MCP for item in items)
                    assert "poison" not in items[0].input_schema
                    items[0].input_schema["poison"] = True
                elapsed = 1000 * (perf_counter() - start)
            finally:
                event.remove(conn.sync_connection, "before_cursor_execute", observe)
        print(f"n={count} {phase} sql={len(statements)} hashes={hashes} ms={elapsed:.2f}")
        assert len(statements) == sql and hashes == total_hashes
        assert "FROM agent_versions" in statements[0]
        if sql == 2:
            assert "FROM tool_revisions" in statements[1] and " IN (" in statements[1]

    await measure("cold", 2, count + 1)
    await measure("warm", 1, 1)
    await measure("single", 1, 1)
    await measure("foreign", 1, 0)
