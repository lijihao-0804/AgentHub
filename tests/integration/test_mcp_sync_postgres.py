"""Run with AGENTHUB_MCP_POSTGRES=1 and cached postgres:16-alpine."""

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from packages.agent_runtime.models import Tool, ToolRevision
from packages.control_plane.models import OrganizationMembership, User
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.mcp.client import McpDiscoveryOutcome, NormalizedMcpTool
from packages.mcp.models import McpConnection
from packages.mcp.service import McpConnectionService
from tests.integration.test_enhancement3a_mcp_connections import (
    ADMIN_PERMISSIONS,
    ENDPOINT,
    context_for,
    create_workspace,
)
from tests.integration.test_eval07_runner import db, isolated_pg
from tests.support.settings import declared_settings

__all__ = ["db", "isolated_pg"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("AGENTHUB_MCP_POSTGRES") != "1", reason="local PG16 opt-in"),
]


class Catalog:
    def __init__(self):
        self.types = {"one": "string", "two": "string"}
        self.gate = None

    async def discover_tools(self, target, secret):
        tools = tuple(
            NormalizedMcpTool(
                name,
                None,
                name,
                {"type": "object", "properties": {"x": {"type": kind}}},
                None,
                None,
            )
            for name, kind in self.types.items()
        )
        if self.gate:
            await self.gate()
        return McpDiscoveryOutcome(tools)


@pytest_asyncio.fixture
async def setup(db):
    remote = Catalog()
    service = McpConnectionService(settings=declared_settings(testing=True), adapter=remote)
    async with db() as session:
        owner, workspace, org = await create_workspace(session)
        email = f"{uuid4()}@example.test"
        other = User(email=email, normalized_email=email, password_hash="unused")
        session.add(other)
        await session.flush()
        session.add(OrganizationMembership(organization_id=org, user_id=other.id, role="ADMIN"))
        await session.commit()
        admins = [
            context_for(user.id, workspace.id, org, ADMIN_PERMISSIONS) for user in (owner, other)
        ]
        connection = await service.create_connection(
            session,
            admins[0],
            name="test",
            endpoint_url=ENDPOINT,
            auth_type="NONE",
            secret=None,
            enabled=True,
        )
    return service, remote, admins, connection["id"], workspace.id


async def _import(service, session, admin, cid, name):
    return await service.import_tool(
        session,
        admin,
        cid,
        remote_tool_name=name,
        identity=name,
        name=name,
        effect="WRITE",
        risk_level="HIGH",
        approval_policy="ALWAYS",
        timeout_seconds=15,
    )


async def _review(db, setup):
    service, remote, admins, cid, _ = setup
    async with db() as session:
        for name in remote.types:
            await _import(service, session, admins[0], cid, name)
        remote.types.update(one="integer", two="boolean")
        rows = await service.diff_discovered_tools(session, admins[0], cid)
    assert [r["changed_fields"] for r in rows] == [["input_schema"]] * 2
    return [(r["tool_id"], r["revision_id"], r["remote_hash"]) for r in rows]


async def _history(db, ws):
    async with db() as session:
        rows = list(
            await session.scalars(
                select(ToolRevision)
                .where(ToolRevision.workspace_id == ws)
                .order_by(ToolRevision.revision_number, ToolRevision.tool_id)
            )
        )
        assert set(await session.scalars(select(Tool.id).where(Tool.workspace_id == ws))) == {
            row.tool_id for row in rows
        }
        assert all(canonical_json_hash(row.spec) == row.spec_hash for row in rows)
        return rows


@pytest.mark.parametrize("operation", ["sync", "import"])
async def test_competing_admins(db, setup, operation):
    service, remote, admins, cid, ws = setup
    sync = operation == "sync"
    selections = await _review(db, setup) if sync else []
    remote.gate = asyncio.Barrier(2).wait

    async def run(index):
        async with db() as session:
            try:
                if sync:
                    return await service.sync_discovered_tools(
                        session,
                        admins[index],
                        cid,
                        selections=selections[::-1] if index else selections,
                    )
                return await _import(service, session, admins[index], cid, "one")
            except AgentHubError as exc:
                assert exc.status_code == 409 and not session.in_transaction()
                return exc.code

    async with asyncio.timeout(15):
        results = await asyncio.gather(run(0), run(1))
    assert results.count("MCP_SYNC_CONFLICT" if sync else "TOOL_CREATE_FAILED") == 1
    rows = await _history(db, ws)
    assert [r.revision_number for r in rows] == ([1, 1, 2, 2] if sync else [1])
    if sync:
        assert len({row.created_by for row in rows[2:]}) == 1
        for old, new in zip(rows[:2], rows[2:], strict=True):
            assert old.tool_id == new.tool_id and old.spec_hash != new.spec_hash
            assert old.spec["input_schema"]["properties"]["x"]["type"] == "string"
            assert (
                new.spec["input_schema"]["properties"]["x"]["type"]
                == remote.types[new.spec["identity"]]
            )
            assert new.spec == {**old.spec, "input_schema": new.spec["input_schema"]}


@pytest.mark.parametrize("operation", ["sync", "import"])
@pytest.mark.parametrize(
    "change", [{"enabled": False}, {"context_policy": {"fields": ["workspace_id", "user_id"]}}]
)
async def test_connection_changed_during_discovery(db, setup, operation, change):
    service, remote, admins, cid, ws = setup
    sync = operation == "sync"
    selections = await _review(db, setup) if sync else []

    async def edit():
        async with db() as other:
            await service.patch_connection(other, admins[1], cid, change)

    remote.gate = edit
    async with asyncio.timeout(10), db() as session:
        with pytest.raises(AgentHubError) as exc:
            if sync:
                await service.sync_discovered_tools(session, admins[0], cid, selections=selections)
            else:
                await _import(service, session, admins[0], cid, "one")
        assert exc.value.status_code == 409 and not session.in_transaction()
        assert exc.value.code == ("MCP_SYNC_CONFLICT" if sync else "MCP_IMPORT_CONFLICT")
    assert [r.revision_number for r in await _history(db, ws)] == ([1, 1] if sync else [])


async def test_drift_and_rollback_under_lock(db, setup, monkeypatch):
    service, remote, admins, cid, ws = setup
    selections = await _review(db, setup)
    original = [(row.id, row.spec_hash) for row in await _history(db, ws)]
    async with db() as session:

        async def sync():
            return await service.sync_discovered_tools(
                session, admins[0], cid, selections=selections
            )

        remote.types["two"] = "number"
        with pytest.raises(AgentHubError) as exc:
            await sync()
        assert exc.value.code == "MCP_SYNC_CONFLICT" and not session.in_transaction()
        assert [(row.id, row.spec_hash) for row in await _history(db, ws)] == original
        remote.types["two"] = "boolean"

        async def fail_commit():
            assert (
                len(
                    list(
                        await session.scalars(
                            select(ToolRevision.id).where(
                                ToolRevision.workspace_id == ws, ToolRevision.revision_number == 2
                            )
                        )
                    )
                )
                == 2
            )
            # Flush has performed both inserts. Prove another transaction cannot
            # lock either parent or the connection, then abort the actual transaction.
            for model, key in [(McpConnection, cid), *((Tool, s[0]) for s in selections)]:
                async with db() as other:
                    with pytest.raises(DBAPIError) as blocked:
                        await other.execute(
                            select(model.id).where(model.id == key).with_for_update(nowait=True)
                        )
                assert blocked.value.orig.sqlstate == "55P03"
            await session.execute(text("SELECT 1/0"))

        with monkeypatch.context() as patch:
            patch.setattr(session, "commit", fail_commit)
            with pytest.raises(DBAPIError) as error:
                await sync()
            assert error.value.orig.sqlstate == "22012" and not session.in_transaction()
        assert [(row.id, row.spec_hash) for row in await _history(db, ws)] == original
        assert len(await sync()) == 2
