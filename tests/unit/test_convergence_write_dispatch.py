"""Offline checks at the last handoff and the read-only receipt boundary."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import pytest
from mcp_types import CallToolResult

from packages.core.execution_context.dispatch import bind_dispatch_fence
from packages.mcp.client import (
    GuardedAsyncTransport,
    McpClientAdapter,
    McpRemoteError,
    _Observation,
)
from packages.tools.actions import (
    ActionExecutionResult,
    ActionExecutionStatus,
    ActionRuntime,
    WriteDispatchFence,
)
from packages.tools.contracts import ToolEffect, ToolSourceKind

pytestmark = pytest.mark.asyncio


async def test_old_call_cannot_spend_next_borrowers_claim_during_peer_check():
    def claim():
        return WriteDispatchFence(
            AsyncMock(return_value=True),
            asyncio.Event(),
            None,
            consume=AsyncMock(return_value=True),
        )

    old, new = claim(), claim()
    observation = _Observation(in_call_phase=True, dispatch_fence=old)

    async def switch():
        old.stopped.set()
        observation.dispatch_fence = new

    inner = SimpleNamespace(
        authorize_request_peer=lambda: "192.0.2.1",
        revalidate=switch,
        handle_async_request=AsyncMock(side_effect=AssertionError("unexpected send")),
    )
    transport = GuardedAsyncTransport(inner, allow_private_targets=False, observation=observation)
    request = httpx2.Request("POST", "https://example.test/mcp", json={"method": "tools/call"})
    with pytest.raises(McpRemoteError):
        await transport.handle_async_request(request)
    inner.handle_async_request.assert_not_awaited()
    old.consume.assert_not_awaited()
    new.consume.assert_not_awaited()


async def test_borrower_revoked_during_transport_wait_never_consumes():
    active = AsyncMock(side_effect=[True, False])
    consume = AsyncMock(return_value=True)
    fence = WriteDispatchFence(active, asyncio.Event(), None, consume=consume)
    assert await fence.allowed()
    observation = _Observation(in_call_phase=True, dispatch_fence=fence)
    with pytest.raises(McpRemoteError):
        await observation.authorize_call()
    assert not observation.call_dispatched and fence.refused
    consume.assert_not_awaited()


async def test_explicit_uncertainty_is_not_a_success_even_without_error_flag():
    response = CallToolResult(content=[], structuredContent={"dispatch_state": "UNKNOWN_OUTCOME"})
    outcome = await McpClientAdapter._decide(
        MagicMock(), response, max_result_bytes=1024, output_schema=None
    )
    assert outcome.status.name == "INDETERMINATE"


@pytest.mark.parametrize("receipt", ["confirmed", "lost", "lease_lost"])
async def test_one_write_then_only_readback_under_live_claim(receipt):
    consume = AsyncMock(return_value=True)
    fence = WriteDispatchFence(AsyncMock(return_value=True), asyncio.Event(), None, consume=consume)
    observation = _Observation(in_call_phase=True, dispatch_fence=fence)
    revision = uuid4()
    calls = []

    async def write(actor, tool, arguments, *, idempotency_key):
        await observation.authorize_call()
        calls.append(("write", idempotency_key))
        return ActionExecutionResult(
            ActionExecutionStatus.UNKNOWN_OUTCOME, reconcile_revision_id=revision
        )

    async def read(actor, tool, read_id, *, idempotency_key):
        assert read_id == revision
        calls.append(("read", idempotency_key))
        if receipt == "lost":
            raise TimeoutError
        if receipt == "lease_lost":
            fence.stopped.set()
        return ActionExecutionResult.succeeded({"receipt_hash": "a" * 64})

    executor = SimpleNamespace(execute=write, reconcile_remote=read)
    runtime = ActionRuntime(session_factory=MagicMock(), mcp_executor=executor)
    tool = SimpleNamespace(effect=ToolEffect.WRITE, source_kind=ToolSourceKind.MCP)
    with bind_dispatch_fence(fence):
        result = await runtime.execute(SimpleNamespace(), tool, {}, idempotency_key="stable")
        with pytest.raises(McpRemoteError):
            await observation.authorize_call()
    assert result.status == ("SUCCEEDED" if receipt == "confirmed" else "UNKNOWN_OUTCOME")
    assert calls == [("write", "stable"), ("read", "stable")]
    consume.assert_awaited_once()
