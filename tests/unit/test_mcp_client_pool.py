"""Offline transport, isolation and lifecycle checks for workspace MCP calls."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from packages.core.config.settings import Settings
from packages.mcp.client import (
    MCP_TARGET_FORBIDDEN,
    DispatchState,
    McpCallStatus,
    McpClientAdapter,
    McpConnectionTarget,
)
from packages.mcp.models import McpAuthType
from packages.mcp.pool import McpSessionPool
from packages.mcp.production import close_production_mcp_clients
from packages.mcp.runtime import McpToolExecutor
from packages.tools.contracts import ToolEffect, ToolSourceKind
from tests.support.settings import declared_settings

pytestmark = pytest.mark.asyncio


def settings():
    return declared_settings(testing=True, environment="test", mcp_allow_private_targets=True)


def target(url="https://mcp.example.test/mcp"):
    return McpConnectionTarget(uuid4(), url, McpAuthType.BEARER, workspace_id=uuid4())


async def call(adapter, destination, secret="sample", timeout=3, **kwargs):
    return await adapter.call_tool(
        destination,
        secret,
        tool_name="echo",
        arguments={},
        timeout_seconds=timeout,
        max_result_bytes=1024,
        **kwargs,
    )


class LocalServer:
    """Minimal HTTP/1.1 peer forcing the SDK's legacy initialize negotiation."""

    def __init__(self):
        self.connections = 0
        self.sockets = []
        self.requests = []
        self.closed = asyncio.Event()
        self.live = 0

    async def handle(self, reader, writer):
        self.connections += 1
        connection = self.connections
        self.live += 1
        try:
            while line := await reader.readline():
                verb = line.decode().split()[0]
                headers = {}
                while (line := await reader.readline()) != b"\r\n":
                    name, value = line.decode().split(":", 1)
                    headers[name.lower()] = value.strip()
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                data = json.loads(body or b"{}")
                method = data.get("method", verb)
                self.sockets.append((method, connection))
                self.requests.append((method, headers))
                extra = ""
                status = "200 OK"
                result = {}
                if method == "initialize":
                    extra = "Mcp-Session-Id: local-session\r\n"
                    result = {
                        "protocolVersion": data["params"]["protocolVersion"],
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "local", "version": "1"},
                    }
                elif method == "tools/call":
                    result = {"content": [{"type": "text", "text": "ok"}]}
                elif method == "tools/list":
                    result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
                elif method == "GET":
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
                    await writer.drain()
                    await reader.read()
                    return
                elif verb == "DELETE":
                    status = "204 No Content"
                elif "id" not in data:
                    status = "202 Accepted"
                payload = (
                    json.dumps({"jsonrpc": "2.0", "id": data.get("id"), "result": result}).encode()
                    if "id" in data
                    else b""
                )
                writer.write(
                    (
                        f"HTTP/1.1 {status}\r\n{extra}Content-Type: application/json\r\n"
                        f"Content-Length: {len(payload)}\r\n\r\n"
                    ).encode()
                    + payload
                )
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            self.live -= 1
            if not self.live:
                self.closed.set()


async def test_env_qps_reaches_production_executor_and_local_http(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AGENTHUB_"):
            monkeypatch.delenv(key)
    assert Settings(_env_file=None).mcp_connection_qps == 0
    for invalid in ("-1", "1001", "1.5"):
        monkeypatch.setenv("AGENTHUB_MCP_CONNECTION_QPS", invalid)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)
    monkeypatch.setenv("AGENTHUB_MCP_CONNECTION_QPS", "1")
    config = Settings(
        _env_file=None, environment="test", testing=True, mcp_allow_private_targets=True
    )
    peer = LocalServer()
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.execute = AsyncMock()
    workspace, connection = uuid4(), uuid4()
    async with await asyncio.start_server(peer.handle, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"

        async def write(ws, conn):
            row = SimpleNamespace(id=conn, endpoint_url=url, auth_type="NONE", enabled=True)
            session.execute.return_value.first = MagicMock(return_value=row)
            tool = SimpleNamespace(
                source_kind=ToolSourceKind.MCP,
                effect=ToolEffect.WRITE,
                mcp_tool_name="echo",
                mcp_connection_id=conn,
                mcp_output_schema=None,
                timeout_seconds=3,
            )
            return await McpToolExecutor(factory, settings=config).execute_write(
                SimpleNamespace(workspace_id=ws), tool, {}, idempotency_key=str(uuid4())
            )

        try:
            assert (await write(workspace, connection)).status == "SUCCEEDED"
            refused = await write(workspace, connection)
            assert refused.status == "FAILED" and refused.failure_code == "MCP_RATE_LIMIT"
            assert (await write(workspace, uuid4())).status == "SUCCEEDED"
            assert (await write(uuid4(), connection)).status == "SUCCEEDED"
        finally:
            await close_production_mcp_clients()
    assert session.execute.await_count == 3
    assert [method for method, _ in peer.requests].count("tools/call") == 3


async def test_sdk_reuses_handshake_session_and_sockets_without_key_leakage():
    peer = LocalServer()
    adapter = McpClientAdapter(settings())
    async with await asyncio.start_server(peer.handle, "127.0.0.1", 0) as server:
        dest = target(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp")
        try:
            for key in ("write:1", None, "write-2"):
                outcome = await call(
                    adapter,
                    dest,
                    idempotency_key=key,
                    context_headers={"x-agenthub-idempotency-key": "spoof"},
                )
                assert outcome.status == McpCallStatus.OK, (outcome, peer.requests)
        finally:
            await adapter.aclose()
        await asyncio.wait_for(peer.closed.wait(), 2)
    assert peer.live == 0
    assert len({sock for method, sock in peer.sockets if method == "tools/call"}) == 1, peer.sockets
    assert [m for m, _ in peer.requests].count("initialize") == 1
    assert all(m != "tools/list" for m, _ in peer.requests)
    calls = [h for m, h in peer.requests if m == "tools/call"]
    assert [h.get("x-agenthub-idempotency-key") for h in calls] == ["write:1", None, "write-2"]
    assert all(h["mcp-session-id"] == "local-session" for h in calls)
    assert all(h["authorization"] == "Bearer sample" for h in calls)
    assert all("x-agenthub-idempotency-key" not in h for m, h in peer.requests if m != "tools/call")
    assert [m for m, _ in peer.requests].count("DELETE") == 1


class Factory:
    def __init__(self):
        self.opens = 0
        self.closes = 0
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.keys = []

    @asynccontextmanager
    async def open(self, dest, secret, obs):
        owner = asyncio.current_task()
        self.opens += 1

        async def invoke(name, args):
            obs.mark_dispatched()
            self.keys.append(obs.idempotency_key)
            self.started.set()
            await self.release.wait()
            return SimpleNamespace(content=[])

        try:
            yield SimpleNamespace(call_tool=invoke)
        finally:
            assert asyncio.current_task() is owner
            self.closes += 1
            self.closed.set()


async def test_rotation_endpoint_context_and_workspace_boundaries():
    factory = Factory()
    adapter = McpClientAdapter(settings(), factory.open)
    dest = target()
    other = replace(dest, workspace_id=uuid4())
    for destination, token, expected in [
        (dest, "a", 1),
        (other, "a", 2),
        (dest, "a", 2),
        (dest, "b", 3),
        (dest, "a", 4),
        (replace(dest, endpoint_url=dest.endpoint_url + "/v2"), "a", 5),
        (replace(dest, auth_type=McpAuthType.NONE), "a", 6),
        (replace(dest, workspace_id=None), "a", 7),
        (replace(dest, workspace_id=None), "a", 8),
    ]:
        assert (await call(adapter, destination, token)).status == McpCallStatus.OK
        assert factory.opens == expected
    for profile in ("one", "two", "two"):
        await call(adapter, dest, context_headers={"X-AgentHub-Research-Profile": profile})
    assert factory.opens == 10
    await adapter.aclose()
    await adapter.aclose()
    assert factory.closes == 10
    assert (await call(adapter, dest)).dispatch == DispatchState.NOT_DISPATCHED


async def test_idle_expiry_and_lru_capacity():
    factory = Factory()
    adapter = McpClientAdapter(
        settings(), factory.open, McpSessionPool(max_sessions=2, idle_ttl_seconds=0.15)
    )
    a, b, c = target(), target(), target()
    for dest in (a, b, a, c, a):
        await call(adapter, dest)
    assert (factory.opens, factory.closes) == (3, 1)
    factory.closed.clear()
    await asyncio.wait_for(factory.closed.wait(), 2)
    await call(adapter, c)
    assert factory.opens == 4
    await adapter.aclose()
    assert factory.closes == 4


async def test_shutdown_drains_inflight_and_rejects_waiters():
    factory = Factory()
    factory.release.clear()
    adapter = McpClientAdapter(settings(), factory.open, McpSessionPool(max_sessions=1))
    dest = target()
    first = asyncio.create_task(call(adapter, dest, idempotency_key="first"))
    await asyncio.wait_for(factory.started.wait(), 1)
    for waiting in (dest, target()):
        outcome = await call(adapter, waiting, timeout=0.03, idempotency_key="second")
        assert outcome.dispatch == DispatchState.NOT_DISPATCHED
    assert factory.opens == 1
    shutdown = asyncio.create_task(adapter.aclose())
    await asyncio.sleep(0)
    assert not shutdown.done()
    factory.release.set()
    assert (await first).status == McpCallStatus.OK
    await asyncio.wait_for(shutdown, 1)
    assert factory.keys == ["first"]
    assert factory.closes == 1


async def test_cancel_after_dispatch_retires_without_retry():
    factory = Factory()
    factory.release.clear()
    adapter = McpClientAdapter(settings(), factory.open)
    dest = target()
    task = asyncio.create_task(call(adapter, dest, idempotency_key="once"))
    await asyncio.wait_for(factory.started.wait(), 1)
    task.cancel()
    assert (await task).status == McpCallStatus.INDETERMINATE
    factory.release.set()
    assert (await call(adapter, dest)).status == McpCallStatus.OK
    await adapter.aclose()
    assert factory.keys == ["once", None]
    assert factory.opens == factory.closes == 2


@pytest.mark.parametrize("key", ["", "a\r\nb", "x " * 3, "é", "a" * 129, 1])
async def test_invalid_key_fails_before_session_open(key):
    factory = Factory()
    adapter = McpClientAdapter(settings(), factory.open)
    outcome = await call(adapter, target(), idempotency_key=key)
    assert outcome.dispatch == DispatchState.NOT_DISPATCHED
    assert factory.opens == 0


async def test_dns_change_blocks_warm_socket_before_write(monkeypatch):
    peer = LocalServer()
    adapter = McpClientAdapter(settings())
    async with await asyncio.start_server(peer.handle, "127.0.0.1", 0) as server:
        dest = target(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp")

        async def changed(*args, **kwargs):
            return ("127.0.0.2",)

        try:
            assert (await call(adapter, dest)).status == McpCallStatus.OK
            monkeypatch.setattr("packages.mcp.client.authorize_endpoint", changed)
            outcome = await call(adapter, dest, idempotency_key="blocked")
            assert outcome.failure_code == MCP_TARGET_FORBIDDEN
            assert outcome.dispatch == DispatchState.NOT_DISPATCHED
        finally:
            await adapter.aclose()
        assert [m for m, _ in peer.requests].count("tools/call") == 1


async def test_initialization_timeout_releases_slot_and_next_call_can_open():
    factory = Factory()
    interrupted = asyncio.Event()

    @asynccontextmanager
    async def open_client(dest, secret, observation):
        if not interrupted.is_set():
            try:
                await asyncio.Event().wait()
            finally:
                interrupted.set()
        async with factory.open(dest, secret, observation) as client:
            yield client

    adapter = McpClientAdapter(settings(), open_client, McpSessionPool(max_sessions=1))
    dest = target()
    try:
        outcome = await call(adapter, dest, timeout=0.05, idempotency_key="never")
        assert outcome.dispatch == DispatchState.NOT_DISPATCHED
        await asyncio.wait_for(interrupted.wait(), 1)
        assert (await call(adapter, dest)).status == McpCallStatus.OK
        assert factory.keys == [None]
    finally:
        await adapter.aclose()


async def test_parallel_borrowers_use_separate_request_state_in_one_session():
    factory = Factory()
    factory.release.clear()
    adapter = McpClientAdapter(settings(), factory.open)
    dest = target()
    try:
        first = asyncio.create_task(call(adapter, dest, idempotency_key="one"))
        await asyncio.wait_for(factory.started.wait(), 1)
        second = asyncio.create_task(call(adapter, dest, idempotency_key="two"))
        await asyncio.sleep(0)
        assert factory.keys == ["one"]
        factory.release.set()
        outcomes = await asyncio.gather(first, second)
        assert all(o.status == McpCallStatus.OK for o in outcomes)
        assert factory.keys == ["one", "two"]
        assert factory.opens == 1
    finally:
        factory.release.set()
        await adapter.aclose()
