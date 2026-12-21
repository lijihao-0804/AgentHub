"""Shared MCP admission at runtime, management and reconciliation boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from apps.api.app import create_app
from apps.api.routes import mcp_connections
from packages.core.config.settings import Settings
from packages.mcp import production
from packages.mcp.client import DispatchState
from packages.mcp.rate_limit import RATE_LIMIT, RATE_UNAVAILABLE
from packages.mcp.service import TOOL_EDIT, McpConnectionService
from tests.unit.test_mcp_p16 import failure, runtime
from tests.unit.test_mcp_write_strategy import UNKNOWN
from tests.unit.test_mcp_write_strategy import setup as setup

pytestmark = pytest.mark.asyncio


@pytest.fixture
def limiter(monkeypatch):
    factory = MagicMock()
    rate = factory.return_value
    rate.admit = AsyncMock(return_value=None)
    rate.aclose = AsyncMock()
    monkeypatch.setattr(production, "RedisRateLimit", factory)
    return factory


def configure(settings):
    settings.mcp_connection_qps = 3
    settings.mcp_connection_qps_backend = "redis"
    settings.redis_url = "redis://example.invalid:6379/0"


async def test_disabled_does_not_contact_redis_and_invalid_backend_is_rejected(
    limiter, monkeypatch
):
    monkeypatch.setenv("AGENTHUB_MCP_CONNECTION_QPS_BACKEND", "redis")
    settings = Settings(_env_file=None, mcp_connection_qps=0)
    assert settings.mcp_connection_qps_backend == "redis"
    assert await production.admit_connection_rate(settings, uuid4(), uuid4()) is None
    limiter.assert_not_called()
    with pytest.raises(ValidationError):
        Settings(_env_file=None, mcp_connection_qps_backend="shared-typo")


async def test_retry_is_charged_and_pool_is_closed(limiter):
    executor, context, tool = runtime()
    configure(executor.settings)
    executor.adapter.call_tool.return_value = failure()
    rate = limiter.return_value
    rate.admit.side_effect = [None, RATE_LIMIT]
    result, _ = await executor._call(context, tool, {})
    assert result.failure_code == RATE_LIMIT
    assert result.dispatch is DispatchState.NOT_DISPATCHED
    executor.adapter.call_tool.assert_awaited_once()
    assert rate.admit.await_count == 2
    limiter.assert_called_once_with(executor.settings.redis_url)
    await production.close_production_mcp_clients()
    rate.aclose.assert_awaited_once()


async def test_lost_redis_reply_does_not_dispatch_or_retry_write(setup, limiter):
    configure(setup.settings)
    limiter.return_value.admit.side_effect = TimeoutError("do not disclose")
    result = await setup.run()
    assert result.status == "FAILED"
    assert result.failure_code == RATE_UNAVAILABLE
    assert "do not disclose" not in str(result)
    setup.call.assert_not_awaited()
    limiter.return_value.admit.assert_awaited_once()


async def test_uncertain_write_preserved_if_receipt_budget_is_unavailable(setup, limiter):
    configure(setup.settings)
    limiter.return_value.admit.side_effect = [None, ConnectionError()]
    setup.call.return_value = UNKNOWN
    assert (await setup.run()).status == "UNKNOWN_OUTCOME"
    setup.call.assert_awaited_once()
    attempts = limiter.return_value.admit.await_args_list
    assert len(attempts) == 2 and attempts[0] == attempts[1]


async def test_cancel_during_redis_probe_releases_slot_without_extending_breaker(limiter):
    executor, context, tool = runtime()
    configure(executor.settings)
    guard = production.connection_guard(context.workspace_id, tool.mcp_connection_id)
    guard.failures = 3
    guard.reopen_at = asyncio.get_running_loop().time()
    entered = asyncio.Event()

    async def block(*args):
        entered.set()
        await asyncio.Event().wait()

    limiter.return_value.admit.side_effect = block
    task = asyncio.create_task(executor._call(context, tool, {}))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert guard.active == 0 and not guard.probing and guard.failures == 3
    assert guard.enter(asyncio.get_running_loop().time()) is None
    assert guard.probing
    guard.leave(guard.generation, asyncio.get_running_loop().time(), True)
    executor.adapter.call_tool.assert_not_awaited()


@pytest.mark.parametrize("suffix", ["test", "discover-tools", "diff-tools"])
@pytest.mark.parametrize("reason,status", [(RATE_LIMIT, 429), (RATE_UNAVAILABLE, 503)])
async def test_management_routes_use_the_current_app_limiter(
    monkeypatch, limiter, suffix, reason, status
):
    workspace, connection = uuid4(), uuid4()
    settings = Settings(_env_file=None, testing=True, environment="test")
    configure(settings)
    app = create_app(settings)
    app.dependency_overrides[mcp_connections.get_workspace_context] = lambda: SimpleNamespace(
        workspace_id=str(workspace), permissions={TOOL_EDIT}
    )
    app.dependency_overrides[mcp_connections.get_db_session] = object
    monkeypatch.setattr(McpConnectionService, "_outbound", AsyncMock(return_value=(object(), None)))
    limiter.return_value.admit.return_value = reason
    endpoint = f"/api/v1/workspaces/{workspace}/mcp-connections/{connection}/{suffix}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(endpoint)
    assert response.status_code == status
    assert response.json()["error"]["code"] == reason
    assert response.headers["retry-after"] == "1"
    limiter.return_value.admit.assert_awaited_once_with(workspace, connection, 3)
