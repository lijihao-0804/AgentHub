"""Offline contract tests for signed MCP contexts and encrypted HTTP credentials."""

import hashlib
import hmac
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import pytest
from pydantic import ValidationError

from apps.api.schemas.mcp_connections import McpConnectionPatchRequest
from packages.core.errors.exceptions import AgentHubError
from packages.mcp.auth import SIGNATURE, McpContextPolicy, signed_headers
from packages.mcp.client import (
    DispatchState,
    GuardedAsyncTransport,
    McpCallOutcome,
    McpCallStatus,
    McpClientAdapter,
    McpConnectionTarget,
    McpRemoteError,
    _Observation,
)
from packages.mcp.models import McpAuthType
from packages.mcp.runtime import McpToolExecutor
from packages.mcp.security import McpSecretCipher
from packages.mcp.service import McpConnectionService
from packages.tools.contracts import ToolSourceKind
from tests.support.settings import declared_settings

URL = "https://ops.invalid/mcp"
KEY = "offline-only-" * 4
POLICY = McpContextPolicy(
    enabled=True, audience="ops", key_version="v2", fields=("workspace_id", "user_id")
)


@pytest.fixture
def binding():
    return dict(
        workspace_id=str(uuid4()),
        connection_id=str(uuid4()),
        endpoint_url=URL,
        audience="ops",
        key_version="v2",
        fields=["workspace_id", "user_id", "organization_id"],
        secret=KEY,
    )


@pytest.mark.parametrize(
    "fields", [[], ["workspace_id"] * 2, ["workspace_id", "permissions"], ["user_id"]]
)
def test_context_is_closed(fields):
    with pytest.raises(ValidationError):
        McpConnectionPatchRequest(context_policy={**POLICY.model_dump(), "fields": fields})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"workspace_id": str(uuid4())},
        {"connection_id": str(uuid4())},
        {"endpoint_url": URL + "/"},
        {"audience": "other"},
        {"key_version": "v1"},
        {"fields": ["workspace_id"]},
        {"secret": ""},
    ],
)
async def test_untrusted_policy_refuses_before_dispatch_even_with_legacy_binding(
    monkeypatch, binding, change
):
    workspace, connection = uuid4(), uuid4()
    binding.update(workspace_id=str(workspace), connection_id=str(connection))
    monkeypatch.setenv("AGENTHUB_MCP_CONTEXT_GRANTS", json.dumps([{**binding, **change}]))
    monkeypatch.setenv("AGENTHUB_MCP_CONTEXT_SECRET", KEY)
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    record = SimpleNamespace(
        id=connection,
        endpoint_url=URL,
        auth_type="NONE",
        enabled=True,
        context_policy=POLICY.model_dump(),
    )
    session.execute = AsyncMock(return_value=SimpleNamespace(first=lambda: record))
    adapter = SimpleNamespace(call_tool=AsyncMock())
    executor = McpToolExecutor(
        factory,
        adapter=adapter,
        settings=SimpleNamespace(
            mcp_context_trusted_connection_id=connection,
            mcp_context_trusted_endpoint_url=URL,
            mcp_tool_result_max_bytes=1024,
        ),
    )
    definition = SimpleNamespace(
        source_kind=ToolSourceKind.MCP,
        mcp_tool_name="lookup",
        mcp_connection_id=connection,
        timeout_seconds=3,
        mcp_output_schema=None,
    )
    context = SimpleNamespace(workspace_id=str(workspace), user_id="alice")
    outcome, _ = await executor._call(context, definition, {}, idempotency_key="key")
    assert outcome.dispatch is DispatchState.NOT_DISPATCHED
    assert outcome.failure_code == "MCP_AUTH_POLICY_INVALID"
    adapter.call_tool.assert_not_awaited()
    record.context_policy = {"enabled": False}
    adapter.call_tool.return_value = McpCallOutcome(
        McpCallStatus.OK, DispatchState.DEFINITE_RESPONSE
    )
    await executor._call(context, definition, {})
    assert "context_headers" not in adapter.call_tool.call_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "name", "sent"),
    [
        (McpAuthType.CUSTOM_HEADER, "X-Api-Key", "sample"),
        (McpAuthType.OAUTH2, None, "Bearer sample"),
    ],
)
async def test_wire_signature_auth_and_cleanup(monkeypatch, binding, kind, name, sent):
    workspace, connection = uuid4(), uuid4()
    binding.update(workspace_id=str(workspace), connection_id=str(connection))
    monkeypatch.setenv("AGENTHUB_MCP_CONTEXT_GRANTS", json.dumps([binding]))
    ctx = SimpleNamespace(workspace_id=str(workspace), user_id="alice", research_profile="private")
    headers = signed_headers(POLICY, workspace, connection, URL, ctx)
    claims = dict(
        workspace_id=str(workspace),
        connection_id=str(connection),
        user_id="alice",
        audience="ops",
        key_version="v2",
        timestamp=headers["X-AgentHub-Context-Timestamp"],
        nonce=headers["X-AgentHub-Context-Nonce"],
    )
    payload = json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()
    assert headers[SIGNATURE] == hmac.new(KEY.encode(), payload, hashlib.sha256).hexdigest()
    assert len(headers) == 8
    assert "X-AgentHub-Research-Profile" not in headers
    assert "X-AgentHub-Organization-Id" not in headers
    settings = declared_settings(testing=True, environment="test")
    service = McpConnectionService(
        settings=settings, cipher=McpSecretCipher.from_settings(settings)
    )
    encrypted = service._secret_for(kind, "sample")
    assert encrypted and "sample" not in encrypted
    obs = _Observation(context_headers=headers)
    dest = McpConnectionTarget(connection, URL, kind, workspace, auth_header=name)
    McpClientAdapter._set_auth(dest, service._decrypt(encrypted), obs)
    assert "sample" not in repr(obs)

    async def handle(request):
        assert request.headers[name or "Authorization"] == sent
        if name:
            assert "Authorization" not in request.headers
        for key, value in headers.items():
            if key not in (SIGNATURE, "X-AgentHub-Context-Nonce", "X-AgentHub-Context-Timestamp"):
                assert request.headers[key] == value
        wire = dict(
            claims,
            nonce=request.headers["X-AgentHub-Context-Nonce"],
            timestamp=request.headers["X-AgentHub-Context-Timestamp"],
        )
        assert wire["nonce"] != claims["nonce"]
        raw = json.dumps(wire, sort_keys=True, separators=(",", ":")).encode()
        assert request.headers[SIGNATURE] == hmac.digest(KEY.encode(), raw, "sha256").hex()
        return httpx2.Response(204)

    transport = GuardedAsyncTransport(
        SimpleNamespace(handle_async_request=handle, authorize_request_peer=lambda: "8.8.8.8"),
        allow_private_targets=False,
        observation=obs,
    )
    request = httpx2.Request("GET", URL)
    await transport.handle_async_request(request)
    assert (name or "Authorization") not in request.headers
    assert SIGNATURE not in request.headers


@pytest.mark.parametrize(
    "header",
    [
        None,
        "Host",
        "Cookie",
        "Authorization",
        "X-AgentHub-Idempotency-Key",
        "X-Forwarded-Token",
        "X-Api-Key\r\nBad: x",
    ],
)
def test_custom_auth_rejects_reserved_and_malformed(header):

    target = McpConnectionTarget(uuid4(), URL, McpAuthType.CUSTOM_HEADER, auth_header=header)
    with pytest.raises(McpRemoteError):
        McpClientAdapter._set_auth(target, "sample", _Observation())


def test_credential_injection_rejected_before_encryption():
    with pytest.raises(AgentHubError):
        McpConnectionService(
            settings=declared_settings(testing=True, environment="test")
        )._secret_for(McpAuthType.OAUTH2, "value\r\nInjected: header")


@pytest.mark.asyncio
async def test_custom_header_pool_isolation_and_release():
    opened = []

    @asynccontextmanager
    async def factory(target, secret, observation):
        assert target.signed_context is None
        opened.append(observation)
        yield object()

    adapter = McpClientAdapter(declared_settings(testing=True, environment="test"), factory)
    dest = McpConnectionTarget(
        uuid4(), URL, McpAuthType.CUSTOM_HEADER, uuid4(), signed_context={SIGNATURE: "sample"}
    )
    try:
        for name, count in [("X-Api-Key", 1), ("X-Api-Key", 1), ("X-Ops-Token", 2)]:
            obs = _Observation(context_headers={SIGNATURE: "sample"})
            async with adapter._call_session(replace(dest, auth_header=name), "token", obs) as pair:
                _, active = pair
                assert active.credential_header == name
                assert active.authorization == "token"
                assert len(opened) == count
            assert active.authorization is None
            assert active.context_headers == {}
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_catalog_requires_exact_grant_and_sends_scoped_claims(monkeypatch, binding):
    from uuid import UUID

    workspace = UUID(binding["workspace_id"])
    connection = UUID(binding["connection_id"])
    row = SimpleNamespace(
        id=connection,
        enabled=True,
        auth_type="NONE",
        endpoint_url=URL,
        context_policy=POLICY.model_dump(),
    )
    ctx = SimpleNamespace(
        workspace_id=str(workspace), user_id=str(uuid4()), permissions={"tool_edit"}
    )
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(first=lambda: row)),
        rollback=AsyncMock(),
        commit=AsyncMock(),
        add=MagicMock(),
    )
    opened = []

    @asynccontextmanager
    async def factory(target, secret, obs):
        opened.append(obs.context_headers.copy())
        yield SimpleNamespace(
            protocol_version="test",
            server_info=None,
            list_tools=AsyncMock(return_value=SimpleNamespace(tools=[], next_cursor=None)),
        )

    adapter = McpClientAdapter(declared_settings(testing=True, environment="test"), factory)
    service = McpConnectionService(adapter=adapter)
    monkeypatch.setenv("AGENTHUB_MCP_CONTEXT_GRANTS", json.dumps([binding]))
    await service.test_connection(session, ctx, connection)
    await service.discover_tools(session, ctx, connection)
    from packages.mcp.auth import ContextVerifier

    verifier = ContextVerifier("ops")
    assert len(opened) == 2
    for headers in opened:
        verified = verifier.verify([(k.encode(), v.encode()) for k, v in headers.items()])
        assert verified is not None
        assert verified["workspace_id"] == str(workspace)
        assert verified["connection_id"] == str(connection)
        assert verified["user_id"] == ctx.user_id
    # A second key for the same version is ambiguous even if its field set differs.
    conflicting = {**binding, "fields": ["workspace_id"], "secret": "other-" * 7}
    monkeypatch.setenv("AGENTHUB_MCP_CONTEXT_GRANTS", json.dumps([binding, conflicting]))
    with pytest.raises(AgentHubError) as exc:
        await service.diff_discovered_tools(session, ctx, connection)
    assert exc.value.code == "MCP_AUTH_POLICY_INVALID"
    assert len(opened) == 2


@pytest.mark.parametrize(
    ("endpoint", "secret"),
    [
        ("http://ops.invalid/mcp", "sample"),
        (URL, "Bearer sample"),
        (URL, '{"access_token":"sample"}'),
    ],
)
def test_oauth_refuses_plaintext_transport_and_non_token_credentials(endpoint, secret):
    target = McpConnectionTarget(uuid4(), endpoint, McpAuthType.OAUTH2, uuid4())
    with pytest.raises(McpRemoteError):
        McpClientAdapter._set_auth(target, secret, _Observation())


@pytest.mark.asyncio
async def test_empty_discovery_loop_is_bounded():
    client = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=[], next_cursor="again"))
    )
    adapter = McpClientAdapter(declared_settings(testing=True, environment="test"))
    with pytest.raises(McpRemoteError) as exc:
        await adapter._collect_tools(client)
    assert exc.value.failure_code == "MCP_DISCOVERY_INVALID"
    assert client.list_tools.await_count == 2
