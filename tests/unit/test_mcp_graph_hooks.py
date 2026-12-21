"""Offline graph -> MCP adapter -> typed run events and scoped CE-01 reads."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx2
import pytest

from packages.agent_runtime.events import AgentEventEmitter, AgentEventType
from packages.agent_runtime.mcp_hooks import MANIFEST_KEY, restore_mcp_result
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.tool_offload import READ_ARTIFACT, read_tool_artifact_definition
from packages.core.execution_context.dispatch import current_dispatch_fence
from packages.knowledge.blob_store import LocalBlobStore
from packages.mcp.client import (
    DispatchState,
    McpCallOutcome,
    McpCallStatus,
    McpClientAdapter,
    McpConnectionTarget,
)
from packages.mcp.models import McpAuthType
from packages.mcp.responses import McpHooks, bind_hooks, business_hint, current_hooks
from packages.mcp.runtime import McpToolExecutor
from packages.tools.actions import ActionExecutionStatus
from packages.tools.contracts import ToolEffect, ToolResult, ToolSourceKind
from packages.tools.errors import ToolHandlerError
from tests.support.settings import declared_settings

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("failure", ["lost_reply", "cancelled", "internal_type_error"])
async def test_progress_never_prevents_or_repeats_write_dispatch(failure):
    workspace = uuid4()
    target = McpConnectionTarget(uuid4(), "https://example.invalid", McpAuthType.NONE)
    definition = NS(
        source_kind=ToolSourceKind.MCP,
        revision_id=uuid4(),
        timeout_seconds=5,
        mcp_tool_name="refund",
        mcp_connection_id=target.connection_id,
        mcp_output_schema=None,
        effect=ToolEffect.WRITE,
    )
    calls = []
    progress = AsyncMock()

    @asynccontextmanager
    async def factory(target, secret, observation):
        async def legacy(name, arguments):
            observation.mark_dispatched()
            calls.append((name, arguments))
            if failure == "cancelled":
                raise asyncio.CancelledError
            raise httpx2.ReadError("lost reply")

        async def capable(name, arguments, *, progress_callback=None):
            observation.mark_dispatched()
            calls.append((name, arguments))
            if progress_callback is not None:
                await progress_callback(1, 2, None)
            raise TypeError("unexpected keyword argument 'progress_callback'")

        yield NS(call_tool=capable if failure == "internal_type_error" else legacy)

    settings = declared_settings(testing=True, environment="test")
    executor = McpToolExecutor(None, settings=settings, adapter=McpClientAdapter(settings, factory))
    executor._outbound = AsyncMock(return_value=(target, None, NS(forward_idempotency_key=False)))
    with bind_hooks(McpHooks(workspace, definition.revision_id, progress, None)):
        result = await executor.execute_write(
            NS(workspace_id=str(workspace)), definition, {"amount": 1}, idempotency_key="stable"
        )
    assert calls == [("refund", {"amount": 1})]
    assert result.status is ActionExecutionStatus.UNKNOWN_OUTCOME
    if failure == "internal_type_error":
        progress.assert_awaited_once_with(1, 2)
    else:
        progress.assert_not_awaited()


async def test_parallel_graph_progress_and_scoped_readback(tmp_path):
    workspace = uuid4()
    ctx = NS(workspace_id=str(workspace))
    target = McpConnectionTarget(uuid4(), "https://example.invalid", McpAuthType.NONE)
    definition = NS(
        source_kind=ToolSourceKind.MCP,
        revision_id=uuid4(),
        timeout_seconds=5,
        mcp_tool_name="fetch",
        mcp_connection_id=target.connection_id,
        mcp_output_schema=None,
        effect=ToolEffect.READ,
    )
    settings = declared_settings(testing=True, environment="test")

    @asynccontextmanager
    async def factory(target, secret, obs):
        async def invoke(name, args, progress_callback):
            obs.mark_dispatched()
            await asyncio.sleep(0)
            await progress_callback(args["index"], None, "private message")
            resource = NS(uri="file:///private", text=f"row-{args['index']}")
            return NS(content=[NS(type="resource", resource=resource)])

        yield NS(call_tool=invoke)

    executor = McpToolExecutor(None, settings=settings, adapter=McpClientAdapter(settings, factory))
    executor._outbound = AsyncMock(return_value=(target, None, None))

    async def execute(**kwargs):
        data = await executor.execute_read(
            NS(workspace_context=ctx), definition, kwargs["arguments"]
        )
        return ToolResult.success(data)

    service = NS(tool_runtime=NS(execute=execute), tool_artifact_store=LocalBlobStore(tmp_path))
    run = NS(id=uuid4(), agent_version_id=uuid4())
    queue = asyncio.Queue()
    graph = _AgentRunGraph(
        service,
        ctx,
        run,
        emitter=AgentEventEmitter(run_id=str(run.id), agent_version_id=str(run.agent_version_id)),
        event_queue=queue,
    )
    graph._stop_if_requested = AsyncMock(return_value=None)
    graph.step = AsyncMock()
    graph._record_artifacts = AsyncMock()
    state = {
        "runtime": {
            "max_parallel_reads": 2,
            "tool_output_offload": {"enabled": True},
            "context_budget": {},
        },
        "tool_definitions": {
            "fetch": definition,
            READ_ARTIFACT: read_tool_artifact_definition(identity=READ_ARTIFACT),
        },
        "pending_tool_calls": [
            {"name": "fetch", "tool_call_id": str(i), "arguments": {"index": i}} for i in (1, 2)
        ],
    }
    update = await graph.read_execute(state)
    assert current_hooks(workspace, definition.revision_id) is None
    events = [queue.get_nowait() for _ in range(queue.qsize())]
    progress = [e for e in events if e.type is AgentEventType.TOOL_PROGRESS]
    assert {e.payload["tool_call_id"]: e.payload["progress"] for e in progress} == {"1": 1, "2": 2}
    assert "private" not in json.dumps([e.as_dict() for e in events], default=str)
    assert "offloaded_tool_outputs" not in state
    for i in ("1", "2"):
        result = update["executed_observations"][i]
        data = result.data or update["staged_tool_artifacts"][i]["data"]
        ref = data["artifacts"][0]["artifact_ref"]
        read = await graph.read_execute(
            {
                **state,
                **update,
                "pending_tool_calls": [
                    {
                        "name": READ_ARTIFACT,
                        "tool_call_id": "read",
                        "arguments": {"artifact_ref": ref},
                    }
                ],
            }
        )
        assert read["executed_observations"]["read"].data["content"] == "row-" + i


async def test_approval_replay_restores_only_graph_manifest():
    state = {"tool_definitions": {"fetch": NS(source_kind=ToolSourceKind.MCP)}}
    manifests = {
        "art-" + "a" * 32: {"digest": "b" * 64, "size": 5, "tool": "fetch", "format": "text"}
    }
    data = {"structured_content": {MANIFEST_KEY: {"fake": {}}}, MANIFEST_KEY: manifests}
    result = restore_mcp_result(state, {"name": "fetch"}, ToolResult.success(data))
    assert state["offloaded_tool_outputs"] == manifests
    assert MANIFEST_KEY not in result.data
    assert MANIFEST_KEY in data


@pytest.mark.parametrize(
    "fields",
    [
        {"progress": True},
        {"progress": float("inf")},
        {"progress": 2, "total": 1},
        {"progress": 1, "message": "secret"},
    ],
)
async def test_progress_event_rejects_unsafe_data(fields):
    emitter = AgentEventEmitter(run_id="r", agent_version_id="v")
    with pytest.raises(ValueError):
        await emitter.emit("tool.progress", {"tool_call_id": "id", "tool_identity": "t", **fields})


@pytest.mark.parametrize(
    "enabled,status,visible",
    [
        (True, McpCallStatus.TOOL_ERROR, True),
        (False, McpCallStatus.TOOL_ERROR, False),
        ("true", McpCallStatus.TOOL_ERROR, False),
        (True, McpCallStatus.INDETERMINATE, False),
    ],
)
async def test_read_hint_requires_explicit_opt_in_and_definite_error(enabled, status, visible):
    executor = McpToolExecutor(None, settings=NS(mcp_tool_error_hints_enabled=enabled))
    data = {
        "content": ["Invalid\x00 quantity\nminimum 1. token=private", "private"],
        "structured_content": {"secret": "private"},
    }
    outcome = McpCallOutcome(status, DispatchState.DEFINITE_RESPONSE, data=data)
    executor._call = AsyncMock(return_value=(outcome, None))
    with pytest.raises(ToolHandlerError) as caught:
        await executor.execute_read(NS(workspace_context=None), None, {})
    message = caught.value.message
    assert ("Invalid quantity minimum 1" in message) is visible
    assert "private" not in message
    if status is McpCallStatus.TOOL_ERROR:
        write = await executor.execute_write(None, None, {}, idempotency_key="write")
        assert "quantity" not in write.safe_message


@pytest.mark.parametrize(
    "suffix",
    [
        "Bearer private",
        "api_key=private",
        "https://private",
        "C:\\private.exe",
        "a@private.com",
        "/bin/private",
        "password: private",
        "sk-private",
        "cookie=private",
    ],
)
async def test_hint_scrubs_sensitive_text(suffix):
    hint = business_hint({"content": ["Correct date. " + suffix]})
    assert "Correct date" in hint and "private" not in hint
    assert len(business_hint({"content": ["word " * 2000]})) <= 256


async def test_approved_write_stages_once_and_recovers_across_checkpoint_gap(tmp_path):
    ctx = NS(workspace_id=str(uuid4()), permissions={"agent_run", "workspace_read", "tool_run"})
    run = NS(id=uuid4(), agent_version_id=uuid4())
    target = McpConnectionTarget(uuid4(), "https://example.invalid", McpAuthType.NONE)
    definition = NS(
        identity="export",
        source_kind=ToolSourceKind.MCP,
        revision_id=uuid4(),
        effect=ToolEffect.WRITE,
        mcp_tool_name="export",
        timeout_seconds=4,
        mcp_connection_id=target.connection_id,
        mcp_output_schema=None,
    )
    approval = NS(
        id=uuid4(),
        logical_action_id="logical",
        tool_identity="export",
        execution_status="NOT_STARTED",
        decision_status="APPROVED",
        canonical_arguments={},
        idempotency_key="stable",
        failure_code=None,
    )

    async def complete(context, approval_id, *, status, safe_result, **kwargs):
        approval.execution_status = status
        approval.safe_result = safe_result
        return approval

    async def dispatch(target, secret, **kwargs):
        assert kwargs["idempotency_key"] == "stable"
        fence = current_dispatch_fence()
        assert fence is not None
        assert await fence.take()
        await kwargs["progress_callback"](1, 2)
        ref = await kwargs["artifact_sink"]("receipt")
        return McpCallOutcome(
            McpCallStatus.OK,
            DispatchState.DEFINITE_RESPONSE,
            data={"artifacts": [{"artifact_ref": ref}]},
        )

    adapter = NS(call_tool=AsyncMock(side_effect=dispatch))
    executor = McpToolExecutor(
        None, settings=declared_settings(testing=True, environment="test"), adapter=adapter
    )
    executor._outbound = AsyncMock(
        return_value=(target, None, NS(forward_idempotency_key=True, reconcile_tools={}))
    )

    async def execute(context, definition, arguments, *, idempotency_key, **kwargs):
        return await executor.execute_write(
            context, definition, arguments, idempotency_key=idempotency_key
        )

    service = NS(
        trace_sink=None,
        action_runtime=NS(execute=execute),
        tool_artifact_store=LocalBlobStore(tmp_path),
        approval_service=NS(
            claim_execution=AsyncMock(return_value=approval),
            complete_execution=complete,
            authorize_dispatch=AsyncMock(return_value=True),
        ),
        _load_resume_approval=AsyncMock(return_value=approval),
        _authoritative_run_context=AsyncMock(return_value=ctx),
    )
    graph = _AgentRunGraph(service, ctx, run)
    graph.step = AsyncMock()
    graph._emit = AsyncMock()
    graph._stop_if_requested = AsyncMock(return_value=None)
    call = {"name": "export", "tool_call_id": "id", "arguments": {}}
    state = {
        "runtime": {"tool_output_offload": {"enabled": True}, "context_budget": {}},
        "tool_definitions": {"export": definition},
        "proposed_tool_calls": [call],
        "action_calls": [{"call": call, "approval_id": str(approval.id)}],
    }
    first = await graph.action_execute(state)
    replay = await graph.action_execute(state)
    adapter.call_tool.assert_awaited_once()
    assert graph._emit.await_args.args[0] is AgentEventType.TOOL_PROGRESS
    assert first["offloaded_tool_outputs"] == replay["offloaded_tool_outputs"]
    data = replay["executed_observations"]["id"].data
    assert MANIFEST_KEY not in data
    ref = data["artifacts"][0]["artifact_ref"]
    assert await graph._tool_artifacts().load(replay["offloaded_tool_outputs"][ref]) == "receipt"
