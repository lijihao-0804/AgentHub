"""Offline coverage of default adapter ownership across execution boundaries."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.mcp.client import McpCallStatus, McpClientAdapter
from packages.mcp.models import McpAuthType
from packages.mcp.production import close_production_mcp_clients
from packages.mcp.runtime import McpToolExecutor
from packages.mcp.security import McpSecretCipher
from packages.mcp.service import McpConnectionService
from packages.tools.contracts import ToolSourceKind
from tests.support.settings import declared_settings


@pytest.mark.asyncio
async def test_default_clients_reuse_rotate_and_drain(monkeypatch):
    settings = declared_settings(testing=True, environment="test")
    cipher = McpSecretCipher.from_settings(settings)
    workspace = uuid4()
    record = SimpleNamespace(
        id=uuid4(),
        endpoint_url="https://offline.invalid/mcp",
        auth_type=McpAuthType.BEARER,
        enabled=True,
        secret_ciphertext=cipher.encrypt("first"),
    )
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.execute = AsyncMock()
    session.execute.return_value.first = MagicMock(return_value=record)
    definition = SimpleNamespace(
        source_kind=ToolSourceKind.MCP,
        mcp_tool_name="echo",
        mcp_connection_id=record.id,
        timeout_seconds=2,
        mcp_output_schema=None,
    )
    opened = []
    closed = []

    @asynccontextmanager
    async def offline(self, target, secret, observation):
        opened.append(target.workspace_id)
        try:
            yield SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(content=[])))
        finally:
            closed.append(target.workspace_id)

    monkeypatch.setattr(McpClientAdapter, "_default_client", offline)

    async def run(workspace_id):
        executor = McpToolExecutor(factory, settings=settings.model_copy())
        outcome, _ = await executor._call(
            SimpleNamespace(workspace_id=workspace_id), definition, {}
        )
        assert outcome.status is McpCallStatus.OK

    service = McpConnectionService(settings=settings)
    try:
        target, _ = await service._outbound(session, workspace, record.id)
        assert target.workspace_id == workspace
        initial = service.adapter
        assert McpToolExecutor(factory, settings=settings).adapter is initial
        await run(workspace)
        await run(workspace)
        assert opened == [workspace]
        record.secret_ciphertext = cipher.encrypt("second")
        await run(workspace)
        assert closed == [workspace]
        other = uuid4()
        await run(other)
        assert opened == [workspace, workspace, other]
        settings.mcp_connect_timeout_seconds = 4
        rotated = service.adapter
        assert rotated is not initial
        await run(workspace)
        assert len(opened) == 4
    finally:
        await close_production_mcp_clients()
    assert len(closed) == len(opened)
    await close_production_mcp_clients()
    assert service.adapter is not rotated
    await close_production_mcp_clients()


@pytest.mark.asyncio
async def test_injected_clients_remain_caller_owned():
    adapter = AsyncMock(spec=McpClientAdapter)
    assert McpToolExecutor(MagicMock(), adapter=adapter).adapter is adapter
    assert McpConnectionService(adapter=adapter).adapter is adapter
    await close_production_mcp_clients()
    adapter.aclose.assert_not_called()
