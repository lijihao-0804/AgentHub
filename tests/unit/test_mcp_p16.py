"""Offline MCP runtime and catalog regression tests."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.schemas.mcp_connections import McpToolDiff
from packages.agent_runtime.models import ToolRevision
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.mcp.client import DispatchState, McpCallOutcome, McpCallStatus
from packages.mcp.production import ConnectionGuard, connection_guard
from packages.mcp.runtime import McpToolExecutor
from packages.mcp.service import McpConnectionService
from packages.mcp.strategy import McpWriteStrategy
from packages.tools.contracts import ToolEffect, ToolSourceKind

pytestmark = pytest.mark.asyncio


def runtime():
    context = SimpleNamespace(workspace_id=uuid4())
    definition = SimpleNamespace(
        source_kind=ToolSourceKind.MCP,
        effect=ToolEffect.READ,
        mcp_connection_id=uuid4(),
        mcp_tool_name="echo",
        mcp_output_schema=None,
        timeout_seconds=5,
    )
    adapter = SimpleNamespace(call_tool=AsyncMock())
    executor = McpToolExecutor(
        MagicMock(),
        settings=SimpleNamespace(
            mcp_context_trusted_connection_id=None, mcp_tool_result_max_bytes=500
        ),
        adapter=adapter,
    )
    target = SimpleNamespace(connection_id=definition.mcp_connection_id)
    executor._outbound = AsyncMock(return_value=(target, None, McpWriteStrategy()))
    return executor, context, definition


def failure(code="MCP_CONNECT_FAILED", *, dispatched=False, http=False):
    return McpCallOutcome(
        McpCallStatus.INDETERMINATE if dispatched else McpCallStatus.FAILED,
        DispatchState.MAYBE_DISPATCHED if dispatched else DispatchState.NOT_DISPATCHED,
        failure_code=code,
        transient_http=http,
    )


async def test_rolling_qps_is_bounded_and_does_not_claim_probe():
    guard = ConnectionGuard()
    assert guard.enter(0.8, qps=2) is None
    guard.leave(0, 0.8, True)
    assert guard.enter(1.1, qps=2) is None
    guard.leave(0, 1.1, True)
    guard.reopen_at = 1.2
    for _ in range(100):
        assert guard.enter(1.7, qps=2) == "MCP_RATE_LIMIT"
    assert not guard.probing and not guard.active and len(guard._starts) == 2
    assert guard.enter(1.8, qps=2) is None
    assert guard.probing


async def test_pre_dispatch_retry_consumes_qps(monkeypatch):
    executor, ctx, tool = runtime()
    executor.settings.mcp_connection_qps = 1
    executor.adapter.call_tool.return_value = failure()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    outcome, _ = await executor._call(ctx, tool, {})
    assert outcome.failure_code == "MCP_RATE_LIMIT"
    assert outcome.dispatch is DispatchState.NOT_DISPATCHED
    executor.adapter.call_tool.assert_awaited_once()


async def test_hint_normalization_cannot_reconstruct_credential():
    executor, ctx, tool = runtime()
    target, _, policy = executor._outbound.return_value
    executor._outbound.return_value = target, "sample123", policy
    executor.adapter.call_tool.return_value = McpCallOutcome(
        McpCallStatus.TOOL_ERROR,
        DispatchState.DEFINITE_RESPONSE,
        data={"content": ["Retry sample\u200b123"]},
    )
    outcome, _ = await executor._call(ctx, tool, {})
    assert outcome.data is None


async def test_pre_dispatch_retry_refreshes_credentials_and_shares_deadline(monkeypatch):
    executor, ctx, tool = runtime()
    outbound = executor._outbound.return_value
    executor._outbound.side_effect = [
        (outbound[0], secret, outbound[2]) for secret in ("a", "b", "c")
    ]
    ok = McpCallOutcome(McpCallStatus.OK, DispatchState.DEFINITE_RESPONSE)
    call = executor.adapter.call_tool
    call.side_effect = [failure(), failure("MCP_PROTOCOL_ERROR", http=True), ok]
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    assert await executor._call(ctx, tool, {}) == (ok, None)
    assert [c.args[0] for c in sleep.await_args_list] == [0.1, 0.2]
    assert [c.args[1] for c in call.await_args_list] == ["a", "b", "c"]
    times = [c.kwargs["timeout_seconds"] for c in call.await_args_list]
    assert 0 < times[-1] <= times[0] <= 5


@pytest.mark.parametrize(
    "outcome",
    [
        failure("MCP_AUTH_FAILED"),
        failure("MCP_TARGET_FORBIDDEN"),
        failure("MCP_PROTOCOL_ERROR"),
        failure("MCP_SERVER_UNAVAILABLE"),
        failure(dispatched=True),
        failure("MCP_PROTOCOL_ERROR", http=True, dispatched=True),
    ],
)
async def test_uncertain_or_unclassified_reads_stay_single_attempt(outcome):
    executor, ctx, tool = runtime()
    executor.adapter.call_tool.return_value = outcome
    assert await executor._call(ctx, tool, {}) == (outcome, None)
    executor.adapter.call_tool.assert_awaited_once()


async def test_write_trip_is_shared_and_isolated():
    executor, ctx, tool = runtime()
    tool.effect = ToolEffect.WRITE
    executor.adapter.call_tool.return_value = failure()
    for _ in range(3):
        outcome, _ = await executor._call(ctx, tool, {}, idempotency_key="key")
        assert outcome.failure_code == "MCP_CONNECT_FAILED"
    assert executor.adapter.call_tool.await_count == 3
    other, _, _ = runtime()
    refused, _ = await other._call(ctx, tool, {})
    assert refused.failure_code == "MCP_CIRCUIT_OPEN"
    assert refused.dispatch == DispatchState.NOT_DISPATCHED
    other._outbound.assert_not_awaited()
    assert not connection_guard(uuid4(), tool.mcp_connection_id).failures
    assert not connection_guard(ctx.workspace_id, uuid4()).failures


async def test_single_half_open_probe_and_stale_completions():
    guard = ConnectionGuard()
    for _ in range(4):
        assert guard.enter(1) is None
    assert guard.enter(1) == "MCP_CONCURRENCY_LIMIT"
    for _ in range(3):
        guard.leave(0, 1, False)
    guard.leave(0, 2, True)
    assert guard.enter(30) == "MCP_CIRCUIT_OPEN"
    assert guard.enter(31) is None
    assert guard.enter(31) == "MCP_CIRCUIT_OPEN"
    guard.leave(1, 32, False)
    assert guard.enter(61) == "MCP_CIRCUIT_OPEN"
    assert guard.enter(62) is None
    guard.leave(2, 63, True)
    assert guard.active == guard.reopen_at == guard.failures == 0


async def test_concurrent_calls_release_on_cancellation():
    executor, ctx, tool = runtime()
    gate = asyncio.Event()

    async def wait(*args, **kwargs):
        await gate.wait()

    executor.adapter.call_tool.side_effect = wait
    tasks = [asyncio.create_task(executor._call(ctx, tool, {})) for _ in range(4)]
    try:
        await asyncio.sleep(0)
        outcome, _ = await executor._call(ctx, tool, {})
        assert outcome.failure_code == "MCP_CONCURRENCY_LIMIT"
        assert executor.adapter.call_tool.await_count == 4
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert connection_guard(ctx.workspace_id, tool.mcp_connection_id).active == 0


def catalog():
    service = McpConnectionService()
    session = MagicMock(spec=AsyncSession)
    ctx = SimpleNamespace(
        workspace_id=str(uuid4()), user_id=str(uuid4()), permissions={"tool_edit"}
    )
    connection = uuid4()
    # AsyncSession.execute returns a synchronous Result, including first().
    session.execute.return_value = MagicMock()
    session.execute.return_value.first.return_value = (1, None, {})
    heads = []
    for name in ("one", "two", "missing", "same"):
        spec = {
            "kind": "mcp",
            "identity": name,
            "effect": "WRITE",
            "risk_level": "HIGH",
            "approval_policy": "ALWAYS",
            "timeout_seconds": 15,
            "input_schema": {"type": "object"},
            "description": "",
            "mcp": {"connection_id": str(connection), "tool_name": name, "output_schema": None},
        }
        heads.append(
            ToolRevision(
                id=uuid4(),
                tool_id=uuid4(),
                revision_number=7,
                spec=spec,
                spec_hash=canonical_json_hash(spec),
            )
        )
    session.scalars.return_value = heads

    def flush():
        for item in session.add_all.call_args.args[0]:
            item.id = uuid4()

    session.flush.side_effect = flush
    service.discover_tools = AsyncMock(
        return_value={
            "tools": [
                {
                    "name": name,
                    "description": None,
                    "input_schema": {
                        "type": "object",
                        **({"required": ["value"]} if name == "one" else {}),
                    },
                    "output_schema": {"type": "object"} if name == "two" else None,
                }
                for name in ("one", "two", "new", "same")
            ]
        }
    )
    return service, session, ctx, connection


async def test_diff_and_atomic_revision_upgrade():
    service, session, ctx, connection = catalog()
    rows = [
        McpToolDiff.model_validate(row)
        for row in await service.diff_discovered_tools(session, ctx, connection)
    ]
    assert [row.status for row in rows] == ["CHANGED", "CHANGED", "MISSING", "UNCHANGED", "NEW"]
    assert [row.changed_fields for row in rows[:2]] == [["input_schema"], ["output_schema"]]
    session.commit.assert_not_awaited()
    session.scalars.return_value = session.scalars.return_value[:2]
    result = await service.sync_discovered_tools(
        session,
        ctx,
        connection,
        selections=[(r.tool_id, r.revision_id, r.remote_hash) for r in rows[:2]],
    )
    assert service.discover_tools.await_count == 2
    assert [r["revision_number"] for r in result] == [8, 8]
    session.commit.assert_awaited_once()
    for head, item in zip(
        session.scalars.return_value, session.add_all.call_args.args[0], strict=True
    ):
        assert head.spec_hash == canonical_json_hash(head.spec)
        assert item.spec_hash == canonical_json_hash(item.spec) != head.spec_hash
        for key in ("identity", "effect", "risk_level", "approval_policy", "timeout_seconds"):
            assert item.spec[key] == head.spec[key]


@pytest.mark.parametrize("issue", ["local", "remote", "secret", "missing"])
async def test_batch_refuses_entire_selection(issue):
    service, session, ctx, connection = catalog()
    tools = service.discover_tools.return_value["tools"]
    if issue == "secret":
        tools[1]["input_schema"]["properties"] = {"token": {"type": "string"}}
    rows = await service.diff_discovered_tools(session, ctx, connection)
    session.scalars.return_value = session.scalars.return_value[:2]
    if issue == "local":
        session.scalars.return_value[1].id = uuid4()
    elif issue == "remote":
        tools[1]["output_schema"] = None
    elif issue == "missing":
        tools.pop(1)
    with pytest.raises(AgentHubError) as exc:
        await service.sync_discovered_tools(
            session,
            ctx,
            connection,
            selections=[(r["tool_id"], r["revision_id"], r["remote_hash"]) for r in rows[:2]],
        )
    assert exc.value.code == (
        "TOOL_SPEC_SECRET_FORBIDDEN" if issue == "secret" else "MCP_SYNC_CONFLICT"
    )
    session.add_all.assert_not_called()
    session.commit.assert_not_awaited()
    session.rollback.assert_awaited_once()


async def test_sync_rejects_duplicates_and_checks_permissions_before_discovery():
    service, session, ctx, connection = catalog()
    item = (uuid4(), uuid4(), "a" * 64)
    with pytest.raises(AgentHubError) as exc:
        await service.sync_discovered_tools(session, ctx, connection, selections=[item, item])
    assert exc.value.status_code == 422
    ctx.permissions = {"workspace_read"}
    with pytest.raises(AgentHubError) as exc:
        await service.diff_discovered_tools(session, ctx, connection)
    assert exc.value.status_code == 403
    with pytest.raises(AgentHubError) as exc:
        await service.sync_discovered_tools(session, ctx, connection, selections=[item])
    assert exc.value.status_code == 403
    service.discover_tools.assert_not_awaited()


async def test_retry_budget_exhaustion_opens_circuit(monkeypatch):
    executor, ctx, tool = runtime()
    executor.adapter.call_tool.return_value = failure()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    outcome, _ = await executor._call(ctx, tool, {})
    assert outcome.failure_code == "MCP_CONNECT_FAILED"
    outcome, _ = await executor._call(ctx, tool, {})
    assert outcome.failure_code == "MCP_CIRCUIT_OPEN"
    assert executor.adapter.call_tool.await_count == 3
