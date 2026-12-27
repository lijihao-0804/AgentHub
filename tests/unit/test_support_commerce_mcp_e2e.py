"""Real Streamable-HTTP E2E test for Support Agent + Commerce MCP Server."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
import uvicorn

from apps.commerce_mcp.commerce_data import reset_issued_refunds
from apps.commerce_mcp.server import create_app
from packages.core.config.settings import Settings
from packages.mcp.auth import legacy_headers
from packages.mcp.client import McpClientAdapter, McpConnectionTarget
from packages.mcp.models import McpAuthType
from scripts.bootstrap_local_mcp import (
    AGENT_KIND_MCP_ISOLATION,
    LOCAL_MCP_CATALOG,
    SEEDED_SUPPORT_CUSTOMERS,
    allowed_tools_for_agent_kind,
    validate_agent_tool_isolation,
)
from scripts.local_dev import LOCAL_MCP_SERVERS


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def _running_commerce_mcp() -> AsyncIterator[str]:
    reset_issued_refunds()
    port = _free_port()
    app = create_app(context_secret="offline-commerce-fixture")
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started, "commerce_mcp failed to start on loopback"
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await task
        reset_issued_refunds()


def _local_mcp_settings() -> Settings:
    return Settings(
        environment="local",
        mcp_allow_private_targets=True,
    )


@pytest.mark.asyncio
async def test_support_commerce_mcp_live_http_full_workflow() -> None:
    """Exercise real MCP discovery + all 4 support scenarios + live issue_refund over HTTP."""

    async with _running_commerce_mcp() as endpoint_url:
        adapter = McpClientAdapter(settings=_local_mcp_settings())
        target = McpConnectionTarget(
            connection_id=uuid4(),
            endpoint_url=endpoint_url,
            auth_type=McpAuthType.NONE,
            signed_context=legacy_headers(
                "fixture", "offline-commerce-fixture", audience="commerce-mcp"
            ),
        )

        # 1. Real MCP tools/list discovery
        discovered = await adapter.discover_tools(target, None)
        tool_names = [tool.name for tool in discovered.tools]
        assert tool_names == ["get_order", "get_refund_status", "issue_refund"]

        async def _call(tool_name: str, arguments: dict[str, object]) -> dict[str, object]:
            res = await adapter.call_tool(
                target,
                None,
                tool_name=tool_name,
                arguments=arguments,
                timeout_seconds=10.0,
                max_result_bytes=65536,
            )
            assert res.data is not None
            assert isinstance(res.data.get("structured_content"), dict)
            return dict(res.data["structured_content"])

        # 2. Case 1 (CUS-10291 / ORD-77310): refund ISSUED normally
        ord1 = await _call("get_order", {"customer_ref": "CUS-10291"})
        assert len(ord1["orders"]) == 2

        ref1 = await _call("get_refund_status", {"order_ref": "ORD-77310"})
        assert ref1["refunds"][0]["status"] == "ISSUED"
        assert ref1["refunds"][0]["issued_at"] is not None

        # 3. Case 2 (CUS-10344 / ORD-77412): refund stuck in APPROVED -> issue_refund -> verify!
        ref2_before = await _call("get_refund_status", {"order_ref": "ORD-77412"})
        assert ref2_before["refunds"][0]["status"] == "APPROVED"
        assert ref2_before["refunds"][0]["issued_at"] is None

        issued = await _call(
            "issue_refund",
            {
                "order_ref": "ORD-77412",
                "amount": 415.00,
                "currency": "USD",
                "reason": "Stalled approved refund released after operator approval",
            },
        )
        assert issued["status"] == "ISSUED"
        assert issued["amount"] == 415.00
        assert isinstance(issued["refund_ref"], str) and issued["refund_ref"]

        ref2_after = await _call("get_refund_status", {"order_ref": "ORD-77412"})
        assert len(ref2_after["refunds"]) == 2
        assert ref2_after["refunds"][-1]["status"] == "ISSUED"

        # 4. Case 3 (CUS-10388 / ORD-77455): refund FAILED due to expired card
        ref3 = await _call("get_refund_status", {"order_ref": "ORD-77455"})
        assert ref3["refunds"][0]["status"] == "FAILED"
        assert "expired" in (ref3["refunds"][0]["failure_reason"] or "").lower()

        # 5. Case 4 (CUS-10402 / ORD-77501): delivered, no refund ever requested
        ref4 = await _call("get_refund_status", {"order_ref": "ORD-77501"})
        assert ref4["refunds"] == []


def test_local_dev_and_bootstrap_catalog_cover_all_four_mcp_servers() -> None:
    assert set(LOCAL_MCP_SERVERS) == {
        "commerce_mcp",
        "ops_mcp",
        "warehouse_mcp",
        "literature_mcp",
    }
    ports = [port for _mod, port in LOCAL_MCP_SERVERS.values()]
    assert len(ports) == len(set(ports))  # distinct ports

    assert len(LOCAL_MCP_CATALOG) == 4
    write_tools = [
        (server.connection_name, tool.remote_name, tool.approval_policy, tool.risk_level)
        for server in LOCAL_MCP_CATALOG
        for tool in server.tools
        if tool.effect == "WRITE"
    ]
    assert write_tools == [
        ("commerce-mcp", "issue_refund", "ALWAYS", "HIGH"),
        ("ops-mcp", "rollback_deployment", "ALWAYS", "HIGH"),
        ("literature-mcp", "save_paper_to_library", "ALWAYS", "HIGH"),
        ("literature-mcp", "ingest_paper_to_rag", "ALWAYS", "HIGH"),
        ("literature-mcp", "download_paper_pdf", "ALWAYS", "HIGH"),
    ]
    assert {c["customer_ref"] for c in SEEDED_SUPPORT_CUSTOMERS} == {
        "CUS-10291",
        "CUS-10344",
        "CUS-10388",
        "CUS-10402",
    }

    # Verify strict per-agent MCP isolation (support cannot see ops/warehouse/literature)
    assert set(AGENT_KIND_MCP_ISOLATION) == {
        "support",
        "incident",
        "analysis",
        "research",
        "general",
    }
    support_tools = allowed_tools_for_agent_kind("support")
    assert "commerce_get_order" in support_tools
    assert "commerce_issue_refund" in support_tools
    assert "ops_rollback_deployment" not in support_tools
    assert "wh_query_sql" not in support_tools
    assert "lit_search_papers" not in support_tools

    validate_agent_tool_isolation("support", ["query_customer", "commerce_get_order"])
    with pytest.raises(ValueError, match="cross-domain"):
        validate_agent_tool_isolation("support", ["commerce_get_order", "ops_rollback_deployment"])
    with pytest.raises(ValueError, match="cross-domain"):
        validate_agent_tool_isolation("incident", ["ops_query_logs", "commerce_issue_refund"])
