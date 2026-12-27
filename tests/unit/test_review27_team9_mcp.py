"""Review group 9. Synthetic identities, temporary files and in-process transports only."""

import asyncio
import json
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import mcp_types
import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.commerce_mcp import server as commerce
from apps.literature_mcp import server as literature
from apps.literature_mcp import sources
from apps.literature_mcp.openalex import OpenAlexError
from packages.control_plane.models import AuditLog
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import bind_dispatch_fence
from packages.mcp import auth, local_access
from packages.mcp.client import McpDiscoveryOutcome, NormalizedMcpTool
from packages.mcp.service import McpConnectionService
from packages.tools.actions import CreateTicketActionExecutor
from packages.tools.builtins.calculator import calculate
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolRisk,
    ToolSourceKind,
)
from packages.tools.dispatch_policy import ClaimedReadFence
from packages.tools.errors import ToolHandlerError
from packages.tools.runtime import PublishedToolResolver, ToolRuntime

pytestmark = pytest.mark.asyncio


def raw(headers):
    return [(k.lower().encode(), v.encode()) for k, v in headers.items()]


async def test_team9_download_requires_context_and_budgets_each_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("LITERATURE_MCP_DOWNLOAD_DIR", str(tmp_path))
    pdf = b"%PDF-1.7 local document"
    monkeypatch.setattr(sources, "MAX_WORKSPACE_PDF_BYTES", len(pdf))
    fixture = sources.ExternalScholarlySources(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, content=pdf)),
        dns_resolver=lambda *_: ("93.184.216.34",),
    )
    args = {"paper_id": "openreview:fixture"}
    with pytest.raises(OpenAlexError, match="Trusted workspace"):
        await literature._download_pdf(None, fixture, args)
    assert not list(tmp_path.iterdir())
    ids = []
    for workspace in ("one", "two"):
        with literature.bind_trusted_workspace(workspace):
            result = await literature._download_pdf(None, fixture, args)
            assert result["status"] == "DOWNLOADED"
            ids.append(result["file_id"])
            assert "saved_path" not in result
            assert str(tmp_path) not in json.dumps(result) + literature._summary(
                literature.DOWNLOAD_PAPER_PDF, result
            )
            again = await literature._download_pdf(None, fixture, args)
            assert again["file_id"] == result["file_id"]
            with pytest.raises(OpenAlexError, match="quota"):
                await literature._download_pdf(None, fixture, {"paper_id": "openreview:second"})
    assert ids[0] != ids[1]
    files = list(tmp_path.glob("*/*.pdf"))
    assert len(files) == 2 and files[0].parent != files[1].parent
    assert all(item.read_bytes() == pdf for item in files)


@pytest.mark.parametrize("standard", [False, True])
async def test_team9_fresh_signed_context_and_scoped_profile(monkeypatch, standard):
    workspace, connection = uuid4(), uuid4()
    secret, endpoint = "offline-only-key-" * 3, "https://literature.invalid/mcp"
    now = 1_800_000_000
    monkeypatch.setattr(auth, "time", Obj(time=lambda: now))
    if standard:
        policy = auth.McpContextPolicy(
            enabled=True,
            audience="literature-mcp",
            key_version="v1",
            fields=("workspace_id", "research_profile"),
        )
        grant = policy.model_dump(exclude={"enabled"})
        grant.update(
            secret=secret,
            workspace_id=str(workspace),
            connection_id=str(connection),
            endpoint_url=endpoint,
        )
        monkeypatch.setenv("AGENTHUB_MCP_CONTEXT_GRANTS", json.dumps([grant]))
        ctx = Obj(workspace_id=str(workspace), research_profile="cs_ai")
        headers = auth.signed_headers(policy, workspace, connection, endpoint, ctx)
    else:
        headers = auth.legacy_headers(str(workspace), secret, profile="cs_ai")
    observed = []

    async def inner(*_):
        observed.append(
            (literature._TRUSTED_WORKSPACE_ID.get(), literature._trusted_research_profile())
        )

    middleware = literature._TrustedWorkspaceMiddleware(inner, context_secret=secret)
    fresh, older = headers.fresh(), headers.fresh()
    for wire in (headers, headers, fresh):
        await middleware({"type": "http", "headers": raw(wire)}, None, None)
    now += 61
    await middleware({"type": "http", "headers": raw(older)}, None, None)
    valid = (str(workspace), "cs_ai")
    assert observed == [valid, (None, None), valid, (None, None)]
    assert literature._TRUSTED_WORKSPACE_ID.get() is None


@pytest.mark.parametrize("service", ["ops", "warehouse", "commerce"])
async def test_team9_local_launcher_and_partition(tmp_path, monkeypatch, service):
    role, audience = service + "_mcp", service + "-mcp"
    monkeypatch.setattr(local_access, "_RUNTIME", tmp_path)
    monkeypatch.setenv("AGENTHUB_PROCESS_ROLE", role)
    monkeypatch.delenv(role.upper() + "_CONTEXT_SECRET", raising=False)
    endpoint = next(k for k, v in local_access._DEMOS.items() if v == audience)
    port = int(endpoint.split(":")[-1].split("/")[0])
    handler = commerce.build_server()._request_handlers["tools/call"].handler
    outputs = []
    args = {"order_ref": "ORD-77412"}

    async def inner(scope, receive, send):
        if not outputs:
            params = mcp_types.CallToolRequestParams(
                name="issue_refund",
                arguments={**args, "amount": 1, "currency": "USD", "reason": "test"},
            )
            assert not (await handler(None, params)).is_error
        response = await handler(
            None,
            mcp_types.CallToolRequestParams(
                name="get_refund_status",
                arguments=args,
            ),
        )
        outputs.append(response.structured_content["total"])

    app = local_access.LocalMcpAccess(inner, audience, "127.0.0.1", port, "/mcp", None)
    scope = {"type": "http", "client": ("127.0.0.1", 12345), "headers": []}
    send = AsyncMock()
    await app(scope, None, send)
    assert send.await_args_list[0].args[0]["status"] == 401 and not outputs
    one, two = uuid4(), uuid4()
    for workspace in (one, two, one):
        headers = local_access.local_demo_headers(endpoint, workspace)
        assert str(workspace) not in repr(headers)
        await app({**scope, "headers": raw(headers)}, None, send)
    assert outputs == [2, 1, 2]
    assert local_access.local_demo_headers(endpoint + "/", one) == {}


def management():
    session = MagicMock(spec=AsyncSession)
    context = Obj(
        workspace_id=str(uuid4()),
        user_id=str(uuid4()),
        permissions={"tool_create", "tool_edit"},
        request_id="team9",
        organization=Obj(organization_id=str(uuid4())),
    )
    row = Obj(id=uuid4(), enabled=True, endpoint_url="https://remote.invalid/mcp", auth_type="NONE")
    state = ("unchanged", 1, None)
    active = False
    sql = []

    async def execute(query):
        nonlocal active
        active = True
        sql.append(str(query.compile(dialect=dialect())))
        return Obj(first=lambda: row if "endpoint_url" in sql[-1] else state)

    async def release():
        nonlocal active
        active = False

    async def admit(*_):
        assert not active

    async def discovery(*_):
        assert not active
        return McpDiscoveryOutcome(
            (NormalizedMcpTool("read", None, "private text", {"type": "object"}, None, None),)
        )

    session.execute.side_effect = execute
    session.rollback.side_effect = release
    session.commit.side_effect = release
    adapter = Obj(discover_tools=discovery)
    service = McpConnectionService(adapter=adapter)
    service._admit_remote = admit
    return service, session, context, row.id, sql


async def test_team9_remote_io_outside_transaction_and_approved_read(monkeypatch):
    service, session, context, connection, sql = management()
    await service.discover_tools(session, context, connection)
    _, revision = await service.import_tool(
        session,
        context,
        connection,
        remote_tool_name="read",
        identity="read",
        name="read",
        effect="READ",
        risk_level="HIGH",
        approval_policy="ALWAYS",
        timeout_seconds=5,
    )
    assert revision.spec["effect"] == "READ" and revision.spec["approval_policy"] == "ALWAYS"
    assert "FOR UPDATE" in sql[-1]
    audits = [c.args[0] for c in session.add.call_args_list if isinstance(c.args[0], AuditLog)]
    assert [a.action for a in audits] == ["mcp.connection.discover", "mcp.connection.import"]
    for entry in audits:
        assert str(entry.workspace_id) == context.workspace_id
        assert entry.resource_id == str(connection)
        assert "private text" not in repr(entry.safe_metadata)
        assert "remote.invalid" not in repr(entry.safe_metadata)
    definition = ToolDefinition(
        "read",
        uuid4(),
        "hash",
        "",
        {},
        ToolEffect.READ,
        ToolRisk.HIGH,
        ToolApprovalPolicy.ALWAYS,
        5,
        source_kind=ToolSourceKind.MCP,
    )
    context.permissions.add("tool_run")
    monkeypatch.setattr(PublishedToolResolver, "resolve", AsyncMock(return_value=definition))
    handler = AsyncMock()
    result = await ToolRuntime(session_factory=MagicMock(), mcp_handler=handler).execute(
        context=context,
        agent_version_id=uuid4(),
        tool_identity="read",
        arguments={},
        tool_call_id="team9",
    )
    assert result.error_code == "TOOL_APPROVAL_NOT_AVAILABLE"
    handler.assert_not_awaited()
    claim = (uuid4(), uuid4())
    session.scalar.return_value = "logical-action"
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    context.execution_origin = "API"
    handler.return_value = {"answer": 1}
    fence = ClaimedReadFence(
        active=AsyncMock(return_value=True),
        stopped=asyncio.Event(),
        deadline=None,
        claim=claim,
        restore_context=AsyncMock(return_value=context),
    )
    with bind_dispatch_fence(fence):
        approved = await ToolRuntime(session_factory=factory, mcp_handler=handler).execute(
            context=context,
            agent_version_id=uuid4(),
            tool_identity="read",
            arguments={},
            tool_call_id="team9",
            approval_claim=claim,
        )
    assert approved.data == {"answer": 1}
    handler.assert_awaited_once()


async def test_team9_sync_refuses_busy_parent_without_partial_write():
    service, session, context, connection, sql = management()
    normal = session.execute.side_effect

    async def execute(query):
        result = await normal(query)
        if "NOWAIT" in sql[-1]:
            exc = Exception()
            exc.sqlstate = "55P03"
            raise DBAPIError("busy", {}, exc)
        return result

    session.execute.side_effect = execute
    with pytest.raises(AgentHubError) as error:
        await service.sync_discovered_tools(
            session, context, connection, selections=[(uuid4(), uuid4(), "a" * 64)]
        )
    assert error.value.code == "MCP_SYNC_CONFLICT"
    assert "FOR UPDATE" in sql[-2] and "ORDER BY" in sql[-1]
    assert session.rollback.await_count == 2
    session.add_all.assert_not_called()
    session.commit.assert_not_awaited()


async def test_team9_tool_cancellation_audited_and_propagated(monkeypatch):
    handler = AsyncMock(side_effect=asyncio.CancelledError)
    trace, audit = AsyncMock(), AsyncMock()
    definition = ToolDefinition(
        "read",
        uuid4(),
        "hash",
        "",
        {},
        ToolEffect.READ,
        ToolRisk.LOW,
        ToolApprovalPolicy.NEVER,
        5,
        source_kind=ToolSourceKind.MCP,
    )
    monkeypatch.setattr(PublishedToolResolver, "resolve", AsyncMock(return_value=definition))
    runtime = ToolRuntime(
        session_factory=MagicMock(),
        trace_sink=trace,
        audit_sink=audit,
        mcp_handler=handler,
    )
    with pytest.raises(asyncio.CancelledError):
        await runtime.execute(
            context=Obj(workspace_id=str(uuid4()), permissions={"tool_run"}),
            agent_version_id=uuid4(),
            tool_identity="read",
            arguments={"query": "private text"},
            tool_call_id="team9",
        )
    handler.assert_awaited_once()
    trace.start_span.return_value.end.assert_awaited_once()
    assert trace.start_span.return_value.end.await_args.kwargs["failure_code"] == "CANCELLED"
    audit.record.assert_awaited_once()
    metadata = audit.record.await_args.kwargs["metadata"]
    assert metadata["error_code"] == "CANCELLED" and "private text" not in str(metadata)


async def test_team9_bounded_arithmetic_and_ticket_priority():
    assert (await calculate(None, None, {"expression": "2**-2"}, None))["value"] == 0.25
    with pytest.raises(ToolHandlerError) as error:
        await calculate(None, None, {"expression": "(1e-300)**-12"}, None)
    assert error.value.code == "CALCULATOR_INVALID_ARGUMENT"
    factory = MagicMock()
    for priority in ("urgent", [], None):
        result = await CreateTicketActionExecutor(factory).execute(
            Obj(workspace_id=str(uuid4())),
            None,
            {"customer_ref": "1", "subject": "fixture", "priority": priority},
            idempotency_key="example",
        )
        assert result.failure_code == "TOOL_ARGUMENT_INVALID"
    factory.assert_not_called()
