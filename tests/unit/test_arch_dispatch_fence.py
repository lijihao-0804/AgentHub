"""C03: an approval claim, a dispatch permission and a receipt are separate facts."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.execution_context.dispatch import current_action_claim, current_dispatch_fence
from packages.mcp.client import _Observation
from packages.observability.noop import NoopTraceSink
from packages.tools.actions import ActionExecutionResult, ActionRuntime
from packages.tools.contracts import ToolEffect, ToolResult, ToolSourceKind
from packages.tools.dispatch_policy import DispatchDecision

pytestmark = pytest.mark.asyncio


def _case(*, read=False, allow=True):
    workspace, revision = uuid4(), uuid4()
    context = NS(
        workspace_id=str(workspace), permissions={"agent_run", "workspace_read", "tool_run"}
    )
    run = NS(
        id=uuid4(),
        workspace_id=workspace,
        agent_version_id=uuid4(),
        thread_id=None,
        tool_call_count=0,
        model_step_count=0,
    )
    approval = NS(
        id=uuid4(),
        run_id=run.id,
        workspace_id=workspace,
        agent_version_id=run.agent_version_id,
        logical_action_id="stable",
        idempotency_key="stable",
        tool_identity="example",
        tool_revision_id=revision,
        canonical_arguments={},
        canonical_args_hash=canonical_json_hash({}),
        decision_status="APPROVED",
        execution_status="NOT_STARTED",
        dispatch_started_at=None,
        failure_code=None,
        safe_failure_message=None,
        safe_result=None,
    )
    tool = NS(
        identity="example",
        revision_id=revision,
        source_kind=ToolSourceKind.MCP,
        effect=ToolEffect.READ if read else ToolEffect.WRITE,
        timeout_seconds=2,
    )
    call = {"name": tool.identity, "arguments": {}, "tool_call_id": "provider-id"}
    state = {
        "tool_definitions": {tool.identity: tool},
        "action_calls": [{"call": call, "approval_id": str(approval.id)}],
    }

    async def claim(actor, approval_id):
        assert current_action_claim() == (run.id, "owner", approval.logical_action_id)
        approval.execution_status = "CLAIMED"
        approval.claimed_at = datetime.now(UTC)
        approval.execution_attempt_count = 1
        return NS(**vars(approval))

    async def authorize(actor, claimed, *, owner, run_id, consume):
        assert owner == "owner" and run_id == run.id
        assert claimed.logical_action_id == approval.logical_action_id
        if consume:
            if not allow:
                return False
            assert approval.dispatch_started_at is None
            approval.dispatch_started_at = datetime.now(UTC)
        return True

    async def complete(actor, approval_id, *, status, **kwargs):
        assert current_action_claim() == (run.id, "owner", approval.logical_action_id)
        assert approval_id == approval.id
        approval.execution_status = status.value
        vars(approval).update(kwargs)
        return approval

    approvals = NS(
        claim_execution=AsyncMock(side_effect=claim),
        authorize_dispatch=AsyncMock(side_effect=authorize),
        complete_execution=AsyncMock(side_effect=complete),
        get=AsyncMock(return_value=approval),
    )
    service = NS(
        trace_sink=NoopTraceSink(),
        approval_service=approvals,
        action_runtime=NS(execute=AsyncMock()),
        _load_resume_approval=AsyncMock(return_value=approval),
        _authoritative_run_context=AsyncMock(return_value=context),
    )
    graph = _AgentRunGraph(service, context, run, execution_owner_token="owner")
    graph._stop_if_requested = AsyncMock(return_value=None)
    graph.step = AsyncMock()
    graph._stage_results = AsyncMock(return_value={})
    return graph, state, approval


@pytest.mark.parametrize("take,allow", [(False, True), (True, False)])
async def test_executor_cannot_report_success_without_permission(take, allow):
    graph, state, approval = _case(allow=allow)

    async def execute(*args, **kwargs):
        if take:
            assert not await current_dispatch_fence().take()
        return ActionExecutionResult.succeeded({"untrusted": True})

    graph.service.action_runtime.execute.side_effect = execute
    result = await graph.action_execute(state)
    assert approval.dispatch_started_at is None
    assert approval.execution_status != "SUCCEEDED"
    assert approval.safe_result is None
    assert result.get("run_status") != "SUCCEEDED"
    if allow:
        assert approval.execution_status == "FAILED"
        assert approval.failure_code == "ACTION_NOT_DISPATCHED"
    else:
        graph.service.approval_service.complete_execution.assert_not_awaited()
        assert result["run_status"] == "NEEDS_ATTENTION"


@pytest.mark.parametrize("take", [False, True])
async def test_executor_exception_depends_on_consumption(take):
    graph, state, approval = _case()

    async def execute(*args, **kwargs):
        if take:
            assert await current_dispatch_fence().take()
        raise RuntimeError("lost response")

    graph.service.action_runtime.execute.side_effect = execute
    result = await graph.action_execute(state)
    assert approval.execution_status == ("UNKNOWN_OUTCOME" if take else "FAILED")
    if take:
        assert result["run_status"] == "NEEDS_ATTENTION"
    else:
        assert approval.failure_code == "ACTION_NOT_DISPATCHED"
    await graph.action_execute(state)
    graph.service.action_runtime.execute.assert_awaited_once()


@pytest.mark.parametrize("read", [False, True])
async def test_real_write_consumes_once_and_approved_read_never_consumes(read):
    graph, state, approval = _case(read=read)
    graph._execute_published_read = AsyncMock(return_value=ToolResult.success({"ok": True}))

    async def execute(*args, **kwargs):
        assert await current_dispatch_fence().take()
        return ActionExecutionResult.succeeded({"ok": True})

    graph.service.action_runtime.execute.side_effect = execute
    for _ in range(2):
        result = await graph.action_execute(state)
        assert result["executed_observations"]["provider-id"].data == {"ok": True}
    assert approval.execution_status == "SUCCEEDED"
    assert (approval.dispatch_started_at is not None) == (not read)
    assert graph.service.action_runtime.execute.await_count == int(not read)
    assert graph._execute_published_read.await_count == int(read)
    graph.service.approval_service.complete_execution.assert_awaited_once()


async def test_simulation_never_completes_a_real_write():
    graph, state, approval = _case()
    graph.context.execution_origin = "EVALUATION"
    policy = AsyncMock()
    policy.authorize.return_value = DispatchDecision("SIMULATED", simulated_data={"fake": True})
    executor = AsyncMock()
    graph.service.action_runtime = ActionRuntime(
        session_factory=MagicMock(),
        tool_policy=policy,
        mcp_executor=executor,
    )
    await graph.action_execute(state)
    executor.execute.assert_not_awaited()
    assert approval.dispatch_started_at is None
    assert approval.execution_status == "FAILED"
    assert approval.safe_result is None
    assert policy.record_result.await_args.kwargs["simulated"]
    assert policy.record_result.await_args.kwargs["status"] != "SUCCEEDED"


async def test_cancel_before_send_closes_claim_with_owner():
    graph, state, approval = _case()
    graph.service.action_runtime.execute.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await graph.action_execute(state)
    assert approval.execution_status == "FAILED"
    assert approval.failure_code == "ACTION_NOT_DISPATCHED"
    assert current_action_claim() is None
    assert graph._active_approval_id is None


async def test_consume_ack_lost_is_not_a_definite_failure():
    graph, state, approval = _case()
    graph.service.approval_service.authorize_dispatch.side_effect = [True, TimeoutError()]

    async def execute(*args, **kwargs):
        assert not await current_dispatch_fence().take()
        return ActionExecutionResult.failed("ACTION_NOT_DISPATCHED", "not authorized")

    graph.service.action_runtime.execute.side_effect = execute
    result = await graph.action_execute(state)
    assert approval.execution_status == "UNKNOWN_OUTCOME"
    assert result["run_status"] == "NEEDS_ATTENTION"
    assert current_action_claim() is None


async def test_transport_consumes_once_then_readback_can_confirm_without_resending():
    graph, state, approval = _case()
    lookup_revision = uuid4()
    seen = []

    async def send(*args, **kwargs):
        fence = current_dispatch_fence()
        observation = _Observation(in_call_phase=True, dispatch_fence=fence)
        await observation.authorize_call()
        seen.append(observation.call_dispatched)
        seen.append(await fence.take())
        return ActionExecutionResult(
            ActionExecutionResult.unknown_outcome().status, reconcile_revision_id=lookup_revision
        )

    async def lookup(actor, tool, revision, *, idempotency_key):
        seen.append((revision, idempotency_key, current_dispatch_fence()))
        return ActionExecutionResult.succeeded({"receipt": True})

    executor = NS(
        execute=AsyncMock(side_effect=send), reconcile_remote=AsyncMock(side_effect=lookup)
    )
    graph.service.action_runtime = ActionRuntime(session_factory=MagicMock(), mcp_executor=executor)
    await graph.action_execute(state)
    await graph.action_execute(state)
    assert seen == [True, False, (lookup_revision, "stable", None)]
    assert approval.safe_result == {"receipt": True}
    assert approval.execution_status == "SUCCEEDED"
    executor.execute.assert_awaited_once()
    executor.reconcile_remote.assert_awaited_once()


async def test_pre_dispatch_guard_failure_uses_the_claim():
    graph, state, approval = _case()
    decision = NS(allowed=False, failure_code="DENIED", safe_message="Denied.", cause="scope")
    graph.service.order_ownership_guard_provider = lambda _: NS(
        check=AsyncMock(return_value=decision)
    )
    await graph.action_execute(state)
    graph.service.action_runtime.execute.assert_not_awaited()
    assert approval.failure_code == "DENIED"
    assert approval.execution_status == "FAILED"
    assert current_action_claim() is None


async def test_committed_unknown_wins_over_late_success():
    graph, state, approval = _case()

    async def send(*args, **kwargs):
        await current_dispatch_fence().take()
        return ActionExecutionResult.succeeded({"late": True})

    async def existing(*args, **kwargs):
        assert current_action_claim() == (graph.run.id, "owner", "stable")
        approval.execution_status = "UNKNOWN_OUTCOME"
        approval.failure_code = "ACTION_OUTCOME_UNKNOWN"
        return approval

    graph.service.action_runtime.execute.side_effect = send
    graph.service.approval_service.complete_execution.side_effect = existing
    result = await graph.action_execute(state)
    assert result["run_status"] == "NEEDS_ATTENTION"
    assert result["executed_observations"]["provider-id"].approval_execution == "UNKNOWN_OUTCOME"
    graph.step.assert_not_awaited()


async def test_timeout_after_consumption_only_reports_uncertainty_for_same_claim():
    graph, state, approval = _case()
    graph.finish = AsyncMock()

    async def send(*args, **kwargs):
        await current_dispatch_fence().take()
        raise asyncio.CancelledError

    graph.service.action_runtime.execute.side_effect = send
    with pytest.raises(asyncio.CancelledError):
        await graph.action_execute(state)
    result = await graph._wall_limit_exceeded()
    assert result["run_status"] == "NEEDS_ATTENTION"
    assert approval.execution_status == "UNKNOWN_OUTCOME"
    assert current_action_claim() is None


@pytest.mark.parametrize("allow", [False, True])
async def test_local_executor_requires_both_evaluation_and_run_permission(allow):
    graph, state, approval = _case(allow=allow)
    graph.context.execution_origin = "EVALUATION"
    state["tool_definitions"]["example"].source_kind = ToolSourceKind.BUILTIN
    policy = AsyncMock()
    policy.authorize.return_value = DispatchDecision("ALLOW")
    executor = AsyncMock()
    executor.execute.return_value = ActionExecutionResult.succeeded({"ticket": "local"})
    graph.service.action_runtime = ActionRuntime(
        session_factory=MagicMock(), tool_policy=policy, registry=NS(resolve_for=lambda _: executor)
    )
    result = await graph.action_execute(state)
    policy.authorize.assert_awaited_once()
    assert (approval.dispatch_started_at is not None) == allow
    assert executor.execute.await_count == int(allow)
    if allow:
        assert approval.safe_result == {"ticket": "local"}
    else:
        assert result["run_status"] == "NEEDS_ATTENTION"
        assert policy.record_result.await_args.kwargs["status"] == "FAILED"
        graph.service.approval_service.complete_execution.assert_not_awaited()
