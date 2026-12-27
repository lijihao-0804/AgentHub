from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from packages.core.config.settings import Settings
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.mcp.auth import ContextVerifier
from packages.mcp.client import DispatchState, McpCallOutcome, McpCallStatus, McpClientAdapter
from packages.mcp.models import McpAuthType
from packages.mcp.runtime import McpToolExecutor
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolExecutionContext,
    ToolRisk,
    ToolSourceKind,
)

CONNECTION_ID = UUID(int=1)
OTHER_CONNECTION_ID = UUID(int=2)
WORKSPACE_ID = UUID(int=3)
ENDPOINT = "https://literature.example.test/mcp"
CONTEXT_SECRET = "test-only-context-secret"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trusted_id", "trusted_endpoint", "endpoint", "secret_env", "signed"),
    [
        pytest.param(CONNECTION_ID, ENDPOINT, ENDPOINT, "AGENTHUB", True, id="exact-binding"),
        pytest.param(CONNECTION_ID, ENDPOINT, ENDPOINT, "LITERATURE", True, id="legacy-secret"),
        pytest.param(
            OTHER_CONNECTION_ID, ENDPOINT, ENDPOINT, "AGENTHUB", False, id="different-uuid"
        ),
        pytest.param(
            CONNECTION_ID, ENDPOINT, f"{ENDPOINT}/", "AGENTHUB", False, id="different-path"
        ),
        pytest.param(
            CONNECTION_ID,
            ENDPOINT,
            "https://literature.example.test:443/mcp",
            "AGENTHUB",
            False,
            id="different-url-spelling",
        ),
        pytest.param(None, ENDPOINT, ENDPOINT, "AGENTHUB", False, id="missing-uuid"),
        pytest.param(CONNECTION_ID, None, ENDPOINT, "AGENTHUB", False, id="missing-endpoint"),
        pytest.param(CONNECTION_ID, ENDPOINT, ENDPOINT, None, False, id="missing-secret"),
    ],
)
async def test_literature_context_signing_requires_deployment_binding(
    monkeypatch, trusted_id, trusted_endpoint, endpoint, secret_env, signed
) -> None:
    env = {
        "AGENTHUB_MCP_CONTEXT_TRUSTED_CONNECTION_ID": str(trusted_id) if trusted_id else None,
        "AGENTHUB_MCP_CONTEXT_TRUSTED_ENDPOINT_URL": trusted_endpoint,
        "AGENTHUB_MCP_CONTEXT_SECRET": CONTEXT_SECRET if secret_env == "AGENTHUB" else None,
        "LITERATURE_MCP_CONTEXT_SECRET": CONTEXT_SECRET if secret_env == "LITERATURE" else None,
    }
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    settings = Settings(_env_file=None, environment="test")

    connection = SimpleNamespace(
        id=CONNECTION_ID,
        name="Literature Library" if signed else "literature-mcp",
        endpoint_url=endpoint,
        auth_type=McpAuthType.NONE,
        enabled=True,
    )
    session_factory = MagicMock()
    session = session_factory.return_value.__aenter__.return_value
    result = MagicMock()
    result.first.return_value = connection
    session.execute = AsyncMock(return_value=result)
    adapter = MagicMock(spec=McpClientAdapter)
    adapter.call_tool = AsyncMock(
        return_value=McpCallOutcome(McpCallStatus.OK, DispatchState.DEFINITE_RESPONSE, {"ok": True})
    )
    executor = McpToolExecutor(session_factory, settings=settings, adapter=adapter)
    context = ToolExecutionContext(
        workspace_context=WorkspaceExecutionContext(
            organization=OrganizationContext(
                principal=PrincipalContext(request_id="request", trace_id="trace"),
                organization_id="org",
                org_role="member",
            ),
            workspace_id=str(WORKSPACE_ID),
            research_profile="cs_ai",
        ),
        agent_version_id=UUID(int=4),
        tool_call_id="call",
    )
    definition = ToolDefinition(
        identity="list_library_papers" if signed else "lit_list_library_papers",
        revision_id=UUID(int=5),
        spec_hash="test-hash",
        description="List library papers.",
        input_schema={"type": "object"},
        effect=ToolEffect.READ,
        risk_level=ToolRisk.LOW,
        approval_policy=ToolApprovalPolicy.NEVER,
        timeout_seconds=30,
        source_kind=ToolSourceKind.MCP,
        mcp_connection_id=CONNECTION_ID,
        mcp_tool_name="list_library_papers",
    )

    assert await executor.execute_read(context, definition, {}) == {"ok": True}
    adapter.call_tool.assert_awaited_once()
    if signed:
        headers = adapter.call_tool.call_args.kwargs["context_headers"]
        claims = ContextVerifier("literature-mcp").verify(
            [(k.encode(), v.encode()) for k, v in headers.items()], legacy_secret=CONTEXT_SECRET
        )
        assert claims and claims["workspace_id"] == str(WORKSPACE_ID)
        assert claims["audience"] == "literature-mcp"
        assert claims["research_profile"] == "cs_ai"
    else:
        assert "context_headers" not in adapter.call_tool.call_args.kwargs
