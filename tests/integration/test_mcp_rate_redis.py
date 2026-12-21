"""Additional Redis fault and concurrency probes, using a private ephemeral database."""

import asyncio
import os
from math import ceil
from time import perf_counter
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis

from apps.api.app import create_app
from packages.mcp.production import admit_connection_rate, close_production_mcp_clients
from packages.mcp.rate_limit import RATE_LIMIT, RATE_UNAVAILABLE
from packages.mcp.runtime import McpToolExecutor
from packages.tools.contracts import ToolEffect, ToolSourceKind
from tests.integration.test_ae10_evidence_view import _client
from tests.integration.test_eval07_runner import db, isolated_pg
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_mcp_process_load import redis_instance as redis_instance
from tests.support.settings import declared_settings
from tests.unit.test_mcp_client_pool import LocalServer

__all__ = ["db", "isolated_pg"]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("AGENTHUB_RUN_MCP_LOAD") != "1", reason="local Docker opt-in"),
]


def _settings(url):
    return declared_settings(
        mcp_connection_qps=64, mcp_connection_qps_backend="redis", redis_url=url
    )


@pytest.mark.skipif(os.getenv("AGENTHUB_MCP_POSTGRES") != "1", reason="local PG16 opt-in")
async def test_management_and_runtime_share_real_connection_and_window(db, redis_instance):
    _, url = redis_instance
    settings = declared_settings(
        testing=True,
        environment="test",
        mcp_allow_private_targets=True,
        mcp_connection_qps=1,
        mcp_connection_qps_backend="redis",
        redis_url=url,
    )
    async with db() as session:
        base = await _seed(session, label=f"redis-{uuid4().hex}")
        ws, owner = base["workspace_id"], base["user"].id
    app = create_app(settings)
    app.state.db_session_factory = db
    peer = LocalServer()
    path = f"/api/v1/workspaces/{ws}/mcp-connections"
    async with (
        await asyncio.start_server(peer.handle, "127.0.0.1", 0) as server,
        _client(app, owner, settings) as client,
    ):
        try:
            endpoint = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"
            created = await client.post(path, json={"name": "local", "endpoint_url": endpoint})
            assert created.status_code == 201, created.text
            cid = UUID(created.json()["id"])
            discovery = f"{path}/{cid}/discover-tools"
            first = await client.post(discovery)
            assert first.status_code == 200, first.text
            tool = SimpleNamespace(
                source_kind=ToolSourceKind.MCP,
                effect=ToolEffect.READ,
                revision_id=uuid4(),
                mcp_tool_name="echo",
                mcp_connection_id=cid,
                mcp_output_schema=None,
                timeout_seconds=5,
            )
            executor = McpToolExecutor(db, settings=settings)
            context = SimpleNamespace(workspace_id=ws)
            denied, _ = await executor._call(context, tool, {})
            assert denied.failure_code == RATE_LIMIT
            await asyncio.sleep(1.05)
            await executor.execute_read(SimpleNamespace(workspace_context=context), tool, {})
            blocked = await client.post(discovery)
            assert blocked.status_code == 429, blocked.text
            assert blocked.json()["error"]["code"] == RATE_LIMIT
            assert blocked.headers["retry-after"] == "1"
            methods = [name for name, _ in peer.requests if name.startswith("tools/")]
            assert methods == ["tools/list", "tools/call"]
        finally:
            await close_production_mcp_clients()


async def test_shared_admission_under_contention(redis_instance):
    """Measure Redis admission separately from TLS, database and model latency."""
    _, url = redis_instance
    settings = _settings(url)
    workspace, connection = uuid4(), uuid4()
    latencies = []
    counts = {None: 0, RATE_LIMIT: 0}
    parallelism = 32
    batch = asyncio.Barrier(parallelism)

    async def submit():
        await batch.wait()
        for _ in range(32):
            start = perf_counter()
            reply = await admit_connection_rate(settings, workspace, connection)
            latencies.append(1000 * (perf_counter() - start))
            counts[reply] += 1

    try:
        async with Redis.from_url(url) as control:
            start = perf_counter()
            await asyncio.gather(*(submit() for _ in range(parallelism)))
            elapsed = perf_counter() - start
            keys = await control.keys("agenthub:mcp:qps:v1:*")
            assert len(keys) == 1
            assert 0 < await control.pttl(keys[0]) <= 2000
            members = await control.zrange(keys[0], 0, -1, withscores=True)
            assert 1 <= len(members) <= settings.mcp_connection_qps
            if elapsed < 1:
                assert len(members) == counts[None] == settings.mcp_connection_qps
            assert counts[None] <= ceil(elapsed) * settings.mcp_connection_qps
            assert counts[RATE_LIMIT] > 0
            latencies.sort()
            print(
                "Redis reservations",
                {
                    "attempts": len(latencies),
                    "accepted": counts[None],
                    "denied": counts[RATE_LIMIT],
                    "per_second": round(len(latencies) / elapsed),
                    **{
                        f"p{n}_ms": round(latencies[ceil(len(latencies) * n / 100) - 1], 3)
                        for n in (50, 95, 99)
                    },
                },
            )
            # Closing/replacing a local pool cannot reset the remote budget.
            await close_production_mcp_clients()
            assert await control.exists(keys[0])
            await asyncio.sleep(2.1)
            assert not await control.exists(keys[0])
            assert await admit_connection_rate(settings, workspace, connection) is None
    finally:
        await close_production_mcp_clients()


async def test_timed_out_redis_command_never_reopens_the_local_gate(redis_instance):
    """A server may still process EVAL when the waiting worker has timed out."""
    _, url = redis_instance
    settings = _settings(url)
    settings.mcp_connection_qps = 1
    workspace, connection = uuid4(), uuid4()
    try:
        async with Redis.from_url(url) as control:
            # Reuse a warmed socket to inject the timeout during the write.
            assert await admit_connection_rate(settings, workspace, uuid4()) is None
            await control.execute_command("CLIENT", "PAUSE", 300, "WRITE")
            deadline = asyncio.get_running_loop().time() + 0.06
            refusal = await admit_connection_rate(
                settings, workspace, connection, deadline=deadline
            )
            assert refusal == RATE_UNAVAILABLE
            # Redis may discard a queued command from the disconnected client or
            # apply it. Both possibilities must be safe on the next connection.
            await control.set("test:resume", "1", ex=2)
            responses = [
                await admit_connection_rate(settings, workspace, connection) for _ in range(3)
            ]
            assert responses.count(None) <= 1
            assert set(responses) <= {None, RATE_LIMIT}
            await asyncio.sleep(1.1)
            assert await admit_connection_rate(settings, workspace, connection) is None
    finally:
        await close_production_mcp_clients()
