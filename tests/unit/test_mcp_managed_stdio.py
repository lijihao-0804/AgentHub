"""No subprocesses or network. Real MCP SDK against synthetic byte pipes."""

import asyncio
import hashlib
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import mcp.client.stdio as sdk
import pytest
from pydantic import ValidationError

from apps.api.schemas.mcp_connections import McpConnectionCreateRequest
from packages.control_plane.rbac import WORKSPACE_ADMIN
from packages.core.errors.exceptions import AgentHubError
from packages.mcp import managed_stdio as stdio
from packages.mcp.client import DispatchState, McpCallStatus, McpClientAdapter, McpConnectionTarget
from packages.mcp.models import McpAuthType
from packages.mcp.production import close_production_mcp_clients
from packages.mcp.runtime import McpToolExecutor
from packages.mcp.security import McpTargetError
from packages.mcp.service import McpConnectionService
from packages.tools.contracts import ToolEffect, ToolSourceKind
from tests.support.settings import declared_settings

FLAG = "AGENTHUB_MCP_MANAGED_STDIO_ENABLED"
PINS = "AGENTHUB_MCP_MANAGED_STDIO_PINS"
URL = "stdio://ops"
pytestmark = pytest.mark.asyncio


class Peer:
    def __init__(self):
        self.requests = []
        self.queue = asyncio.Queue()
        self.name = "ops"
        self.payload = None
        self.description = ""
        self.sent = asyncio.Event()
        self.stdout = self.stdin = self

    async def send(self, data):
        req = json.loads(data)
        self.requests.append(req)
        if "id" not in req:
            return
        if req["method"] == "initialize":
            result = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": self.name, "version": "1"},
            }
        elif req["method"] == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "echo",
                        "description": self.description,
                        "inputSchema": {"type": "object"},
                    }
                ]
            }
        else:
            assert req["method"] == "tools/call"
            self.sent.set()
            token = req["params"].get("_meta", {}).get("progressToken")
            if token is not None:
                event = {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": token,
                        "progress": 1,
                        "total": 2,
                        "message": "private-marker",
                    },
                }
                self.queue.put_nowait(json.dumps(event).encode() + b"\n")
            if self.payload is not None:
                if self.payload:
                    self.queue.put_nowait(self.payload)
                return
            result = {"content": [{"type": "text", "text": "ok"}]}
        frame = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}).encode() + b"\n"
        self.queue.put_nowait(frame[:5])
        self.queue.put_nowait(frame[5:])

    async def receive(self, size):
        return await self.queue.get()

    async def aclose(self):
        pass


@pytest.fixture
def rig(monkeypatch, tmp_path):
    peer = Peer()
    start = AsyncMock(return_value=peer)
    stop = AsyncMock()
    monkeypatch.setattr(sdk, "_create_platform_compatible_process", start)
    monkeypatch.setattr(sdk, "_stop_server_process", stop)
    target = McpConnectionTarget(uuid4(), URL, McpAuthType.NONE, uuid4())
    binary = tmp_path.resolve() / "fixture.bin"
    binary.write_bytes((b"MZ" if os.name == "nt" else b"\x7fELF") + b"fixture")
    monkeypatch.setattr(stdio, "_HOST", binary)
    pin = dict(
        workspace_id=str(target.workspace_id),
        connection_id=str(target.connection_id),
        name="ops",
        sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
    )
    monkeypatch.setenv(PINS, json.dumps([pin]))
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("PRIVATE_CREDENTIAL", "never-inherit")
    adapter = McpClientAdapter(declared_settings(testing=True, environment="test"))
    return SimpleNamespace(
        peer=peer, start=start, stop=stop, target=target, pin=pin, adapter=adapter
    )


async def call(rig, target=None, secret=None, **kw):
    return await rig.adapter.call_tool(
        target or rig.target,
        secret,
        tool_name="echo",
        arguments={"data": "; $(ignored)\nnext"},
        timeout_seconds=2,
        max_result_bytes=1024,
        **kw,
    )


async def test_sdk_roundtrip_and_one_shot_isolation(rig, monkeypatch):
    assert (await rig.adapter.test_connection(rig.target, None)).status == "healthy"
    assert (await rig.adapter.discover_tools(rig.target, None)).tools[0].name == "echo"
    assert (await call(rig)).status is McpCallStatus.OK
    assert rig.start.await_count == rig.stop.await_count == 3
    for invocation in rig.start.await_args_list:
        args = invocation.kwargs
        assert args["command"] == str(stdio._HOST)
        assert args["cwd"] == stdio._HOST.parent
        assert args["env"] == {} and args["args"] == []
        assert args["errlog"].name == os.devnull
    assert rig.peer.requests[0]["params"]["clientInfo"]["name"] == "agenthub/ops"
    [request] = [r for r in rig.peer.requests if r["method"] == "tools/call"]
    assert request["params"]["arguments"]["data"] == "; $(ignored)\nnext"
    monkeypatch.delenv(FLAG)
    assert (await call(rig)).dispatch is DispatchState.NOT_DISPATCHED
    assert rig.start.await_count == 3


@pytest.mark.parametrize(
    "url",
    [
        "stdio://Ops",
        "stdio://ops/",
        "stdio://../ops",
        "stdio://ops?args=a",
        "stdio://ops#x",
        "stdio://ops:123",
        "stdio://ops%00",
        "stdio://ops\n",
        "stdio://ops;cmd",
        "stdio://other",
    ],
)
async def test_exact_name(rig, url):
    assert (
        await call(rig, replace(rig.target, endpoint_url=url))
    ).failure_code == "MCP_TARGET_FORBIDDEN"
    rig.start.assert_not_awaited()


async def test_refuse_unbound_and_http_options(rig):
    for change in [
        dict(workspace_id=None),
        dict(workspace_id=uuid4()),
        dict(connection_id=uuid4()),
        dict(auth_type=McpAuthType.BEARER),
        dict(auth_header="X-Api-Key"),
    ]:
        assert (
            await call(rig, replace(rig.target, **change))
        ).dispatch is DispatchState.NOT_DISPATCHED
    for options in [
        dict(secret="sample"),
        dict(context_headers={"X-AgentHub-User-Id": "u"}),
        dict(idempotency_key="key"),
    ]:
        assert (await call(rig, **options)).dispatch is DispatchState.NOT_DISPATCHED
    rig.start.assert_not_awaited()


@pytest.mark.parametrize("field", ["command", "path", "args", "argv", "env", "shell", "cwd"])
async def test_override_forbidden(rig, monkeypatch, field):
    with pytest.raises(ValidationError):
        McpConnectionCreateRequest(name="ops", endpoint_url=URL, **{field: "bad"})
    monkeypatch.setenv(PINS, json.dumps([{**rig.pin, field: "bad"}]))
    with pytest.raises(McpTargetError):
        stdio.managed_pin(URL, rig.target.workspace_id)
    rig.start.assert_not_awaited()


async def test_binary_pin_and_duplicate_grant(rig, monkeypatch):
    stdio._HOST.write_bytes(stdio._HOST.read_bytes() + b"changed")
    assert (await call(rig)).failure_code == "MCP_TARGET_FORBIDDEN"
    monkeypatch.setenv(PINS, json.dumps([rig.pin, rig.pin]))
    with pytest.raises(McpTargetError):
        stdio.managed_pin(URL, rig.target.workspace_id)
    rig.start.assert_not_awaited()


async def test_wrong_service_fails_before_tool_dispatch(rig):
    rig.peer.name = "other"
    result = await call(rig)
    assert result.failure_code == "MCP_TARGET_FORBIDDEN"
    assert result.dispatch is DispatchState.NOT_DISPATCHED
    assert not rig.peer.sent.is_set()
    rig.stop.assert_awaited_once()


@pytest.mark.parametrize(
    ("payload", "code"),
    [(b"private-marker\n", "MCP_PROTOCOL_ERROR"), (b"x" * 20000, "MCP_TOOL_RESULT_TOO_LARGE")],
)
async def test_wire_refusal_after_dispatch_is_indeterminate(rig, payload, code, caplog):
    rig.peer.payload = payload
    result = await call(rig)
    assert result.failure_code == code
    assert result.dispatch is DispatchState.MAYBE_DISPATCHED
    assert result.status is McpCallStatus.INDETERMINATE
    assert "private-marker" not in caplog.text + repr(result)
    rig.stop.assert_awaited_once()


async def test_cancel_after_send_reaps(rig):
    rig.peer.payload = b""
    task = asyncio.create_task(call(rig))
    await asyncio.wait_for(rig.peer.sent.wait(), 2)
    task.cancel()
    assert (await task).dispatch is DispatchState.MAYBE_DISPATCHED
    rig.stop.assert_awaited_once()


async def test_admin_creation_uses_reserved_id(rig, monkeypatch):
    service = McpConnectionService(settings=rig.adapter.settings)
    monkeypatch.setattr(service, "_view", AsyncMock())
    ctx = SimpleNamespace(
        workspace_id=str(rig.target.workspace_id),
        permissions={WORKSPACE_ADMIN},
        organization=SimpleNamespace(principal=SimpleNamespace(user_id=str(uuid4()))),
        user_id=str(uuid4()),
    )
    session = MagicMock(commit=AsyncMock())
    args = dict(name="local", endpoint_url=URL, auth_type="NONE", secret=None, enabled=True)
    await service.create_connection(session, ctx, **args)
    assert session.add.call_args.args[0].id == rig.target.connection_id
    monkeypatch.delenv(FLAG)
    with pytest.raises(AgentHubError):
        await service.create_connection(session, ctx, **args)
    assert session.add.call_count == 2
    assert session.add.call_args_list[0].args[0].action == "mcp.connection.create"


async def test_handshake_limit_precedes_dispatch(rig):
    rig.peer.name = "a" * 5000
    rig.adapter = McpClientAdapter(
        rig.adapter.settings.model_copy(update={"mcp_discovery_max_payload_bytes": 4096})
    )
    outcome = await call(rig)
    assert outcome.failure_code == "MCP_DISCOVERY_PAYLOAD_TOO_LARGE"
    assert outcome.dispatch is DispatchState.NOT_DISPATCHED
    rig.stop.assert_awaited_once()


async def test_only_numeric_progress_reaches_callback(rig, caplog):
    progress = AsyncMock()
    result = await call(rig, progress_callback=progress)
    assert result.status is McpCallStatus.OK
    progress.assert_awaited_once_with(1, 2)
    assert "private-marker" not in caplog.text + repr(result)


@pytest.mark.parametrize("flag", [None, "0", "true", "1 "])
async def test_only_explicit_opt_in_can_start_discovery(rig, monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv(FLAG)
    else:
        monkeypatch.setenv(FLAG, flag)
    outcome = await rig.adapter.test_connection(rig.target, None)
    assert outcome.failure.failure_code == "MCP_TARGET_FORBIDDEN"
    rig.start.assert_not_awaited()


@pytest.mark.parametrize("pins", [None, "[]", "[", "{}", "null"])
async def test_invalid_or_missing_registry_fails_closed(rig, monkeypatch, pins):
    if pins is None:
        monkeypatch.delenv(PINS)
    else:
        monkeypatch.setenv(PINS, pins)
    outcome = await call(rig)
    assert outcome.failure_code == "MCP_TARGET_FORBIDDEN"
    assert outcome.dispatch is DispatchState.NOT_DISPATCHED
    rig.start.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        {"context_policy": {"enabled": True, "audience": "ops", "key_version": "v1"}},
        {"write_strategy": {"forward_idempotency_key": True}},
    ],
)
async def test_patch_rejects_http_options_before_mutating_managed_row(rig, monkeypatch, change):
    service = McpConnectionService(settings=rig.adapter.settings)
    row = SimpleNamespace(
        endpoint_url=URL, auth_type="NONE", context_policy={}, write_strategy={}, enabled=False
    )
    monkeypatch.setattr(service, "_locked", AsyncMock(return_value=row))
    ctx = SimpleNamespace(workspace_id=str(rig.target.workspace_id), permissions={WORKSPACE_ADMIN})
    session = MagicMock(commit=AsyncMock())
    with pytest.raises(AgentHubError) as error:
        await service.patch_connection(
            session, ctx, rig.target.connection_id, {"enabled": True, **change}
        )
    assert error.value.code == "MCP_AUTH_INVALID"
    assert not row.enabled and not row.context_policy and not row.write_strategy
    session.commit.assert_not_awaited()
    rig.start.assert_not_awaited()


async def test_execution_does_not_refresh_remote_schema(rig):
    rig.peer.description = "a" * 24000
    result = await call(rig)
    assert result.status is McpCallStatus.OK
    methods = [r["method"] for r in rig.peer.requests]
    assert methods.count("tools/call") == 1
    assert "tools/list" not in methods


@pytest.mark.parametrize("phase", ["start", "stop"])
async def test_direct_task_cancel_during_process_ownership_transfer(rig, phase):
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def hold(*args, **kwargs):
        entered.set()
        await release.wait()
        finished.set()
        return rig.peer

    getattr(rig, phase).side_effect = hold
    task = asyncio.create_task(call(rig))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    if phase == "start":
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not rig.peer.sent.is_set()
    else:
        assert (await task).dispatch is DispatchState.MAYBE_DISPATCHED
    assert finished.is_set()
    rig.stop.assert_awaited_once_with(rig.peer)


async def test_production_write_oversize_is_unknown_without_retry(rig):
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    row = SimpleNamespace(
        id=rig.target.connection_id,
        endpoint_url=URL,
        enabled=True,
        auth_type="NONE",
        context_policy={"enabled": False},
    )
    session.execute = AsyncMock(return_value=SimpleNamespace(first=lambda: row))
    executor = McpToolExecutor(
        factory,
        settings=rig.adapter.settings.model_copy(update={"mcp_tool_result_max_bytes": 1024}),
    )
    tool = SimpleNamespace(
        source_kind=ToolSourceKind.MCP,
        effect=ToolEffect.WRITE,
        mcp_connection_id=row.id,
        mcp_tool_name="echo",
        timeout_seconds=2,
        mcp_output_schema=None,
        revision_id=uuid4(),
    )
    rig.peer.payload = b"x" * 20000
    try:
        result = await executor.execute_write(
            SimpleNamespace(workspace_id=str(rig.target.workspace_id)),
            tool,
            {},
            idempotency_key="key",
        )
        assert result.status == "UNKNOWN_OUTCOME"
        assert result.failure_code == "MCP_TOOL_RESULT_TOO_LARGE"
        assert sum(r["method"] == "tools/call" for r in rig.peer.requests) == 1
        rig.start.assert_awaited_once()
        rig.stop.assert_awaited_once()
    finally:
        await close_production_mcp_clients()


async def test_retirement_waits_for_stdio_shutdown_and_rejects_new_launches(rig):
    stopping = asyncio.Event()
    release = asyncio.Event()

    async def stop(peer):
        stopping.set()
        await release.wait()

    rig.stop.side_effect = stop
    task = asyncio.create_task(call(rig))
    await asyncio.wait_for(stopping.wait(), 2)
    close = asyncio.create_task(rig.adapter.aclose())
    await asyncio.sleep(0)
    try:
        assert not close.done()
        assert (await call(rig)).dispatch is DispatchState.NOT_DISPATCHED
        rig.start.assert_awaited_once()
    finally:
        release.set()
        await close
    assert (await task).status is McpCallStatus.OK
