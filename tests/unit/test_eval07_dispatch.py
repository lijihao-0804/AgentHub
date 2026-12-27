"""Execution fences must survive cancellation suppression and task/context hops."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.core.execution_context.dispatch import (
    DispatchFence,
    bind_dispatch_fence,
    check_dispatch,
)
from packages.evaluation.runner import ExperimentRunner, _DriverStuck, _FenceLost
from packages.evaluation.scenario_runner import _turn_total
from packages.evaluation.tool_adapter import ToolPolicy
from packages.mcp.client import McpRemoteError, _Observation
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from packages.tools.actions import ActionRuntime
from packages.tools.contracts import (
    ToolApprovalPolicy,
    ToolDefinition,
    ToolEffect,
    ToolRisk,
    ToolSourceKind,
)
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from tests.unit.test_model_gateway_service import FakeAdapter, FakeRepository, request, setup_chain

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("external", [False, True])
async def test_swallowed_cancellation_revokes_children_and_returns_promptly(external):
    runner = ExperimentRunner(lambda: nullcontext(None))
    started = asyncio.Event()
    blocked = asyncio.Event()
    calls = []

    async def drive(run, case, stopped):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            try:
                await asyncio.create_task(check_dispatch())
                calls.append("late")
            except asyncio.CancelledError:
                blocked.set()

    runner._drive_case = drive
    task = asyncio.create_task(runner._timed_case(None, None, None if external else 0.05))
    await asyncio.wait_for(started.wait(), 1)
    if external:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if external else TimeoutError):
        await asyncio.wait_for(task, 1)
    assert blocked.is_set() and not calls


async def test_stuck_driver_gets_second_cancel_without_blocking_supervisor():
    runner = ExperimentRunner(lambda: nullcontext(None))
    exited = asyncio.Event()

    async def drive(*args):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.Event().wait()
        finally:
            exited.set()

    runner._drive_case = drive
    with pytest.raises(_DriverStuck):
        await asyncio.wait_for(runner._timed_case(None, None, 0.04), 1)
    await asyncio.wait_for(exited.wait(), 1)


async def test_revocation_cannot_be_caught_and_published_as_success():
    runner = ExperimentRunner(lambda: nullcontext(None))
    runner._active_case = AsyncMock(side_effect=[1, None, 1])

    async def drive(*args):
        await check_dispatch()
        for _ in range(2):
            with pytest.raises(asyncio.CancelledError):
                await check_dispatch()
        return "fake success"

    runner._drive_case = drive
    with pytest.raises(_FenceLost):
        await runner._timed_case(None, None, 1)
    assert runner._active_case.await_count == 2


@pytest.mark.parametrize("stream", [False, True])
async def test_gateway_rechecks_every_retry_and_fallback(stream):
    context, profiles, credential = setup_chain()
    adapter = FakeAdapter()
    adapter.complete_outcomes["primary"] = [
        ModelGatewayError(ModelGatewayErrorCode.MODEL_TIMEOUT, retryable=True)
    ]
    adapter.stream_outcomes["primary"] = "pre-visible-error"
    gateway = ModelGatewayService(FakeRepository(profiles, [credential]), adapter)
    fence = DispatchFence(AsyncMock(side_effect=[True, True, False]), asyncio.Event(), None)
    args = context, profiles[0].id, request(retry_attempts=2)
    with bind_dispatch_fence(fence), pytest.raises(asyncio.CancelledError):
        if stream:
            async for _ in gateway.stream(*args):
                pytest.fail("leaked stream")
        else:
            await gateway.generate(*args)
    assert adapter.stream_calls + adapter.complete_calls == ["primary"]


@pytest.mark.parametrize("write", [True, False])
async def test_lease_loss_during_policy_prevents_handler_entry(monkeypatch, write):
    fence = DispatchFence(AsyncMock(return_value=True), asyncio.Event(), None)
    context = NS(workspace_id=str(uuid4()), permissions={"tool_run"}, execution_origin="EVALUATION")
    definition = ToolDefinition(
        identity="lookup",
        revision_id=uuid4(),
        spec_hash="a" * 64,
        description="Synthetic lookup",
        source_kind=ToolSourceKind.MCP,
        mcp_connection_id=uuid4(),
        mcp_tool_name="lookup",
        effect=ToolEffect.WRITE if write else ToolEffect.READ,
        input_schema={"type": "object"},
        approval_policy=ToolApprovalPolicy.NEVER,
        risk_level=ToolRisk.LOW,
        timeout_seconds=1,
    )
    handler = AsyncMock()

    async def authorize(*args, **kwargs):
        fence.stopped.set()

    with bind_dispatch_fence(fence), pytest.raises(asyncio.CancelledError):
        if write:
            registry = Mock()
            registry.resolve_for.return_value = NS(execute=handler)
            runtime = ActionRuntime(
                tool_policy=ToolPolicy(),
                session_factory=None,
                registry=registry,
            )
            runtime._evaluation_pep = authorize
            await runtime.execute(context, definition, {}, idempotency_key="stable")
        else:
            monkeypatch.setattr(
                PublishedToolResolver, "resolve", AsyncMock(return_value=definition)
            )
            runtime = ToolRuntime(
                tool_policy=ToolPolicy(),
                session_factory=lambda: nullcontext(None),
                mcp_handler=handler,
            )
            runtime._evaluation_pep = authorize
            await runtime.execute(
                context=context,
                agent_version_id=uuid4(),
                tool_identity="lookup",
                arguments={},
                tool_call_id="c",
            )
    handler.assert_not_awaited()


async def test_transport_owner_uses_borrower_fence_before_send():
    fence = DispatchFence(AsyncMock(return_value=True), asyncio.Event(), None)
    observation = _Observation(in_call_phase=True, dispatch_fence=fence)
    fence.stopped.set()
    with pytest.raises(McpRemoteError):
        observation.mark_dispatched()
    assert not observation.call_dispatched


async def test_transport_authorizes_only_the_original_borrower_at_physical_dispatch():
    consume = AsyncMock(return_value=False)
    fence = DispatchFence(AsyncMock(return_value=True), asyncio.Event(), None, consume=consume)
    observation = _Observation(in_call_phase=True, dispatch_fence=fence)
    assert await fence.allowed()
    with pytest.raises(McpRemoteError):
        await observation.authorize_call()
    consume.assert_awaited_once()
    assert not observation.call_dispatched and fence.lost

    async def switched():
        observation.dispatch_fence = None
        return True

    observation.dispatch_fence = DispatchFence(
        AsyncMock(return_value=True), asyncio.Event(), None, consume=switched
    )
    with pytest.raises(McpRemoteError):
        await observation.authorize_call()
    assert not observation.call_dispatched


async def test_only_complete_nonnegative_turn_usage_is_known():
    assert _turn_total([{"n": 0}, {"n": 42}], "n") == 42
    for missing in [None, -1, False, 1.5]:
        assert _turn_total([{"n": 42}, {"n": missing}], "n") is None
    assert _turn_total([], "n") is None


async def test_case_timer_early_wakeup_keeps_original_deadline(monkeypatch):
    runner = ExperimentRunner(lambda: nullcontext(None))
    started = asyncio.Event()
    wait = asyncio.wait
    loop = asyncio.get_running_loop()
    cancellations = []
    woke_early = False

    async def drive(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations.append(loop.time())
            raise

    async def early_wait(tasks, *, timeout):
        nonlocal woke_early
        if not woke_early:
            woke_early = True
            await started.wait()
            return set(), tasks
        return await wait(tasks, timeout=timeout)

    runner._drive_case = drive
    monkeypatch.setattr(asyncio, "wait", early_wait)
    before = loop.time()
    with pytest.raises(TimeoutError):
        await runner._timed_case(None, None, 0.1)
    assert len(cancellations) == 1
    assert cancellations[0] >= before + 0.1
