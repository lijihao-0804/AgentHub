from copy import copy
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.execution_context.dispatch import (
    bind_dispatch_fence,
    check_dispatch,
    current_dispatch_fence,
)
from packages.mcp.client import McpRemoteError, _Observation
from packages.tools.contracts import ToolApprovalPolicy, ToolResult, ToolRisk
from packages.tools.dispatch_policy import DispatchDecision
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from tests.unit.test_arch_dispatch_fence import _case

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("lost", [True, False])
async def test_read_rechecks_after_connection_setup(lost):
    graph, state, row = _case(read=True)
    graph.run.created_by = uuid4()
    graph.context.user_id = str(graph.run.created_by)
    graph.context.execution_origin = "API"
    obs = _Observation(in_call_phase=True)
    authorize = graph.service.approval_service.authorize_dispatch

    async def handler(**kwargs):
        await check_dispatch()
        obs.dispatch_fence = current_dispatch_fence()
        if lost:
            row.execution_status = "UNKNOWN_OUTCOME"
            graph.run.status = "NEEDS_ATTENTION"
            authorize.side_effect = None
            authorize.return_value = False
        try:
            await obs.authorize_call()
        except McpRemoteError:
            return ToolResult.failure("MCP_CALL_ABANDONED", "Stopped")
        return ToolResult.success({"ok": True})

    graph.service.tool_runtime = AsyncMock()
    graph.service.tool_runtime.execute.side_effect = handler
    graph.service.session_factory = lambda: session
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.return_value = 1
    result = await graph.action_execute(state)
    session.commit.assert_awaited_once()
    assert obs.call_dispatched is not lost
    assert authorize.await_count >= 2
    assert all(not c.kwargs["consume"] for c in authorize.await_args_list)
    assert not obs.dispatch_fence.live()
    if lost:
        assert result["run_status"] == "NEEDS_ATTENTION"
        graph.service.approval_service.complete_execution.assert_not_awaited()
    else:
        assert row.execution_status == "SUCCEEDED"


@pytest.mark.parametrize("bound", [False, True])
async def test_direct_claim_ids_cannot_bypass_evaluation(monkeypatch, bound):
    graph, state, row = _case(read=True)
    graph.context.user_id = str(uuid4())
    graph.context.execution_origin = "API"
    tool = state["tool_definitions"]["example"]
    tool.input_schema = {}
    tool.risk_level = ToolRisk.HIGH
    tool.approval_policy = ToolApprovalPolicy.ALWAYS
    monkeypatch.setattr(PublishedToolResolver, "resolve", AsyncMock(return_value=tool))
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.return_value = row.logical_action_id
    handler = AsyncMock(return_value={"ok": True})
    policy = AsyncMock()
    policy.authorize.return_value = DispatchDecision("SIMULATED", simulated_data={"fake": True})
    runtime = ToolRuntime(session_factory=lambda: session, mcp_handler=handler, tool_policy=policy)
    restored = copy(graph.context)
    restored.execution_origin = "EVALUATION"
    graph.service._restore_origin = AsyncMock(return_value=restored)
    fence = graph._read_dispatch_fence(row, None) if bound else None
    with bind_dispatch_fence(fence):
        result = await runtime.execute(
            context=graph.context,
            agent_version_id=row.agent_version_id,
            tool_identity=tool.identity,
            arguments={},
            tool_call_id="direct",
            approval_claim=(row.run_id, row.id),
        )
    handler.assert_not_awaited()
    if bound:
        graph.service._restore_origin.assert_awaited_once_with(session, graph.context, graph.run)
        request = policy.authorize.await_args.args[1]
        assert request.agent_run_id == row.run_id
        assert request.context.execution_origin == "EVALUATION"
        assert result.data == {"fake": True}
    else:
        policy.authorize.assert_not_awaited()
        assert result.error_code == "TOOL_APPROVAL_NOT_AVAILABLE"
