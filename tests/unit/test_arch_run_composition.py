"""A03: follow ordinary API and worker wiring to the graph and MCP boundaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request

from apps import agent_run_composition
from apps.api.agent_runtime_dependencies import get_production_agent_run_service
from apps.worker.tasks import agent_runs
from packages.agent_runtime import runtime_service
from packages.agent_runtime.completed_action_recovery import ResumeCheckpoint
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.core.config.settings import Settings
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.online.terminal import enqueue_terminal
from packages.evaluation.pricing_adapter import SnapshotPricing
from packages.evaluation.run_adapter import RunGovernance
from packages.evaluation.tool_adapter import ToolPolicy
from packages.knowledge.composition import RetrievalComponents
from packages.mcp.client import McpCallStatus
from packages.mcp.runtime import McpToolExecutor
from packages.tools.contracts import ToolSourceKind


@pytest.fixture(params=["api", "worker"])
def ordinary(request, monkeypatch):
    settings = Settings(
        _env_file=None, testing=True, redis_url="memory://", approval_ttl_seconds=731
    )
    factory = MagicMock()
    components = RetrievalComponents(
        dense=object(), sparse=object(), reranker=object(), index=object()
    )
    monkeypatch.setattr(
        agent_run_composition, "production_retrieval_components", lambda _: components
    )
    if request.param == "api":
        app = FastAPI()
        app.state.settings = settings
        app.state.db_session_factory = factory
        service = get_production_agent_run_service(Request({"type": "http", "app": app}))
    else:
        service = agent_runs._build_service(settings, factory)
    assert service.session_factory is factory
    assert isinstance(service.run_governance, RunGovernance)
    assert isinstance(service.snapshot_pricing, SnapshotPricing)
    assert isinstance(service.approval_service.approval_evidence, ApprovalEvidence)
    assert isinstance(service.tool_runtime.tool_policy, ToolPolicy)
    assert service.action_runtime.tool_policy is service.tool_runtime.tool_policy
    assert service.terminal_observer.func is enqueue_terminal
    assert service.terminal_observer.args == (service.memory_writer.celery_app,)
    return service, settings, factory


@pytest.mark.asyncio
async def test_ordinary_mcp_read_and_approved_write_share_executor(ordinary, monkeypatch):
    service, settings, factory = ordinary
    tools, actions = service.tool_runtime, service.action_runtime
    assert tools.session_factory is tools.audit_sink.session_factory is factory
    assert actions.session_factory is factory
    assert tools.trace_sink is service.trace_sink
    assert service.approval_service.session_factory is factory
    assert service.approval_service.settings is settings
    assert service.approval_service.ttl_seconds == settings.approval_ttl_seconds

    remote = SimpleNamespace(source_kind=ToolSourceKind.MCP, identity="remote")
    read = tools._resolve_handler(remote)
    write = actions.registry.resolve_for(remote)
    executor = read.__self__
    assert isinstance(executor, McpToolExecutor)
    assert read == executor.execute_read
    assert executor.session_factory is factory
    assert executor.settings is settings
    assert write.executor is executor
    context = object()
    outcome = SimpleNamespace(status=McpCallStatus.OK, data={"value": 2})
    call = AsyncMock(return_value=(outcome, None))
    monkeypatch.setattr(executor, "_call", call)
    assert await read(SimpleNamespace(workspace_context=context), remote, {"x": 2}) == outcome.data
    call.assert_awaited_once_with(context, remote, {"x": 2})

    dispatch = AsyncMock()
    monkeypatch.setattr(executor, "execute_write", dispatch)
    result = await write.execute(context, remote, {"x": 1}, idempotency_key="action-1")
    dispatch.assert_awaited_once_with(context, remote, {"x": 1}, idempotency_key="action-1")
    assert result is dispatch.return_value


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True], ids=["initial-stream", "approval-resume"])
async def test_ordinary_graph_invocation(ordinary, resume, monkeypatch):
    service, settings, factory = ordinary
    adapter = service.checkpoint_adapter
    assert adapter.database_url == settings.database_url
    saver = AsyncMock()
    scope = MagicMock()
    scope.__aenter__.return_value = saver
    monkeypatch.setattr(adapter, "checkpointer", lambda: scope)
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        agent_version_id=uuid4(),
        effective_knowledge_snapshots=[],
        effective_wiki_publications=[],
        status="WAITING_APPROVAL" if resume else "RUNNING",
        waiting_approval_id=uuid4(),
    )
    actor = SimpleNamespace(workspace_id=str(run.workspace_id), request_id="request")
    context = SimpleNamespace(**vars(actor), permissions={"agent_run"})
    config = adapter.config_for_run(run.workspace_id, run.id)
    monkeypatch.setattr(service, "_frozen_wiki_publications_intact", AsyncMock(return_value=True))
    monkeypatch.setattr(service, "_complete_run", AsyncMock())
    with patch.object(_AgentRunGraph, "invoke", autospec=True, return_value={}) as invoke:
        if resume:
            session = factory.return_value.__aenter__.return_value
            session.scalar = AsyncMock(side_effect=[run, None])
            approval = SimpleNamespace(decision_status="APPROVED")
            pinned = adapter.config_for_checkpoint(
                run.workspace_id, run.id, checkpoint_id="approved-step", checkpoint_ns=""
            )
            saver.aget_tuple.return_value = SimpleNamespace(config=pinned)
            payload = {"approval_id": str(run.waiting_approval_id)}
            for method, value in {
                "_authoritative_run_context": context,
                "_load_resume_approval": approval,
                "_validate_resume_checkpoint": (None, ResumeCheckpoint(pinned, False)),
                "_resume_required_permissions": {"agent_run"},
                "_transition_resume_to_running": True,
                "_approval_resume_payload": payload,
            }.items():
                monkeypatch.setattr(service, method, AsyncMock(return_value=value))
            monkeypatch.setattr(service.event_reader, "latest_sequence", AsyncMock(return_value=3))
            monkeypatch.setattr(runtime_service.RunEventRecorder, "aclose", AsyncMock())
            await service._resume_owned(
                actor,
                run_id=run.id,
                approval_id=run.waiting_approval_id,
                execution_owner_token="owner",
            )
            saver.aget_tuple.assert_awaited_once_with(config)
            expected = runtime_service.resume_command(payload)
            config = pinned
        else:
            monkeypatch.setattr(service, "_initial_run_context", AsyncMock(return_value=context))
            emitter = runtime_service.AgentEventEmitter(
                run_id=str(run.id),
                agent_version_id=str(run.agent_version_id),
                request_id=actor.request_id,
            )
            await service._produce_stream_body(
                actor,
                run,
                run.agent_version_id,
                asyncio.Queue(),
                emitter,
                {},
                execution_owner_token="owner",
            )
            expected = service._initial_state(run, run.agent_version_id)

    invoke.assert_awaited_once()
    graph = invoke.await_args.args[0]
    assert graph.service is service
    assert graph._summary_job_service({})._require_pricing() is service.snapshot_pricing
    assert graph.context is context
    assert graph.run is run
    assert graph.execution_owner_token == "owner"
    invoke.assert_awaited_once_with(graph, expected, checkpointer=saver, config=config)
    assert service._complete_run.await_args.kwargs["status"] == "SUCCEEDED"
