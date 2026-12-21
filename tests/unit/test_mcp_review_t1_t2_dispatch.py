from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from mcp_types import CallToolResult, TextContent
from sqlalchemy.exc import TimeoutError as SqlTimeout

from packages.mcp.client import DispatchState, McpClientAdapter
from packages.mcp.runtime import McpActionExecutor, McpToolExecutor
from packages.tools.actions import ActionRuntime
from packages.tools.contracts import ToolEffect, ToolSourceKind

pytestmark = pytest.mark.asyncio


@pytest.fixture
def write():
    context = SimpleNamespace(workspace_id=uuid4())
    tool = SimpleNamespace(
        source_kind=ToolSourceKind.MCP,
        effect=ToolEffect.WRITE,
        mcp_connection_id=uuid4(),
        mcp_tool_name="save_paper_to_library",
        mcp_output_schema=None,
        timeout_seconds=5,
        revision_id=uuid4(),
    )
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    row = MagicMock()
    row.first.return_value = SimpleNamespace(
        id=tool.mcp_connection_id,
        endpoint_url="https://literature.test/mcp",
        auth_type="NONE",
        enabled=True,
        write_strategy={
            "forward_idempotency_key": True,
            "reconcile_tools": {str(tool.revision_id): str(uuid4())},
        },
    )
    session.execute = AsyncMock(return_value=row)
    settings = SimpleNamespace(
        mcp_context_trusted_connection_id=None,
        mcp_tool_result_max_bytes=4096,
        mcp_discovery_max_payload_bytes=8192,
        mcp_allow_private_targets=False,
    )
    return context, tool, factory, session, settings


@pytest.mark.parametrize(
    ("message", "state", "expected"),
    [
        ("Readback failed", "UNKNOWN_OUTCOME", "UNKNOWN_OUTCOME"),
        ("The literature server failed to complete this call.", None, "UNKNOWN_OUTCOME"),
        ("paper_id is required and must be a string.", None, "FAILED"),
        (None, None, "UNKNOWN_OUTCOME"),
    ],
)
async def test_literature_write_dispatches_once(write, message, state, expected):
    context, tool, factory, _, settings = write
    sent = []

    @asynccontextmanager
    async def open_client(target, secret, observation):
        async def call_tool(name, arguments):
            observation.mark_dispatched()
            sent.append((name, observation.idempotency_key))
            if message is None:
                raise ConnectionResetError("response lost")
            return CallToolResult(
                isError=True,
                content=[TextContent(text=message)],
                structuredContent={"dispatch_state": state} if state else None,
            )

        yield SimpleNamespace(call_tool=call_tool)

    adapter = McpClientAdapter(settings, client_factory=open_client)
    executor = McpToolExecutor(factory, settings=settings, adapter=adapter)
    try:
        result = await executor.execute_write(
            context, tool, {"paper_id": "W123"}, idempotency_key="key"
        )
    finally:
        await adapter.aclose()
    assert sent == [(tool.mcp_tool_name, "key")]
    assert result.status == expected
    assert (result.reconcile_revision_id is not None) == (expected == "UNKNOWN_OUTCOME")


async def test_connection_query_timeout_never_reaches_adapter_or_reconciliation(write):
    context, tool, factory, session, settings = write
    session.execute.side_effect = SqlTimeout("private connection details")
    adapter = AsyncMock()
    executor = McpToolExecutor(factory, settings=settings, adapter=adapter)
    action = McpActionExecutor(executor)
    action.reconcile_remote = AsyncMock()
    runtime = ActionRuntime(session_factory=factory, mcp_executor=action)
    result = await runtime.execute(context, tool, {}, idempotency_key="key")
    session.execute.assert_awaited_once()
    adapter.call_tool.assert_not_awaited()
    action.reconcile_remote.assert_not_awaited()
    assert result.status == "FAILED"
    assert result.failure_code == "MCP_CONNECTION_RESOLUTION_FAILED"
    assert "private connection details" not in repr(result)


async def test_resolution_failure_has_no_dispatch_or_receipt_binding(write):
    context, tool, factory, session, settings = write
    session.execute.side_effect = SqlTimeout()
    executor = McpToolExecutor(factory, settings=settings, adapter=AsyncMock())
    outcome, read_id = await executor._call(context, tool, {}, idempotency_key="key")
    assert outcome.dispatch is DispatchState.NOT_DISPATCHED
    assert read_id is None
    executor.adapter.call_tool.assert_not_awaited()
