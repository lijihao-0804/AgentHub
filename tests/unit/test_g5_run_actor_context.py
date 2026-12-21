"""G5: exercise the actual queue handlers and graph-to-tool context boundary."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.worker.tasks import agent_runs as worker
from packages.agent_runtime import runtime_service as runtime
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)


@pytest.fixture
def case(monkeypatch):
    actor = uuid4()
    run = AgentRun(
        id=uuid4(),
        workspace_id=uuid4(),
        agent_version_id=uuid4(),
        created_by=actor,
        thread_id=uuid4(),
        thread_turn_id=uuid4(),
        status="RUNNING",
        input_text="find papers",
        research_profile="biomed",
    )
    request = WorkspaceExecutionContext(
        workspace_id=str(run.workspace_id),
        organization=OrganizationContext(
            principal=PrincipalContext(
                request_id="request", trace_id="trace", user_id=str(uuid4())
            ),
            organization_id=str(uuid4()),
            org_role="ADMIN",
        ),
        permissions=frozenset({"agent_run", "tool_run", "approve_action", "stale"}),
        research_profile="cs_ai",
    )
    current = SimpleNamespace(
        active=True, permissions=frozenset({"agent_run", "tool_run", "workspace_read"})
    )

    async def access(session, *, principal, workspace_id):
        assert principal.user_id == str(actor) and workspace_id == run.workspace_id
        context = request.model_copy(
            update={
                "organization": request.organization.model_copy(update={"principal": principal}),
                "permissions": current.permissions,
                "research_profile": "physics_math",
            }
        )
        return SimpleNamespace(context=context)

    monkeypatch.setattr(runtime.TenantService, "get_workspace_access", staticmethod(access))
    origin = AsyncMock(return_value="API")

    async def scalar(statement):
        entity = statement.column_descriptions[0]["entity"]
        if entity is AgentRun:
            return run
        if entity is runtime.User:
            return current.active
        assert entity in (runtime.Approval, AgentRunEvent)
        return None

    session = AsyncMock()
    session.scalar.side_effect = scalar
    session.expunge = Mock()
    session.add = Mock()
    session.__aenter__.return_value = session
    factory = Mock(return_value=session)
    leases = []

    @asynccontextmanager
    async def lease(factory, workspace_id, run_id, **kwargs):
        assert workspace_id == run.workspace_id and run_id == run.id
        leases.append(kwargs)
        yield "owner"

    monkeypatch.setattr(runtime, "run_execution_lease", lease)
    recorder = Mock(spec=runtime.RunEventRecorder)
    monkeypatch.setattr(runtime, "RunEventRecorder", Mock(return_value=recorder))
    tool = AsyncMock()
    service = runtime.AgentRunService(
        factory,
        run_governance=SimpleNamespace(restore_origin=origin),
        tool_runtime=SimpleNamespace(execute=tool),
        summary_request_counter=None,
    )
    complete = AsyncMock(side_effect=lambda *args, **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(service, "_complete_run", complete)
    monkeypatch.setattr(worker, "_build_service", lambda *_: service)
    graphs = []

    async def invoke(graph, initial, **kwargs):
        graphs.append(graph)
        await graph._execute_published_read(
            {}, {"name": "lit_search_papers", "arguments": {"query": "papers"}, "tool_call_id": "r"}
        )
        return {"final_output": "done"}

    monkeypatch.setattr(runtime._AgentRunGraph, "invoke", invoke)
    return SimpleNamespace(
        run=run,
        request=request,
        current=current,
        service=service,
        factory=factory,
        tool=tool,
        complete=complete,
        origin=origin,
        graphs=graphs,
        recorder=recorder,
        leases=leases,
    )


async def _execute(case, path):
    run, service = case.run, case.service
    if path == "local":
        await service.execute_prepared_run(case.request, run_id=run.id)
    elif path == "stream":
        hub = await service.open_stream(
            case.request, agent_version_id=uuid4(), input_text="retry", prepared_run=run
        )
        await hub.wait_closed()
    elif path == "worker":
        await worker._execute_agent_run(
            None,
            workspace_id=run.workspace_id,
            run_id=run.id,
            request_id="queue",
            session_factory=case.factory,
        )
    else:
        run.status = "WAITING_APPROVAL"
        run.waiting_approval_id = uuid4()
        service.approval_service = object()
        service.action_runtime = object()
        config = {
            "configurable": {"thread_id": str(run.id), "checkpoint_ns": "", "checkpoint_id": "one"}
        }
        checkpoint = AsyncMock()
        checkpoint.aget_tuple.return_value = SimpleNamespace(config=config)
        service.checkpoint_adapter = Mock()
        service.checkpoint_adapter.checkpointer.return_value = AsyncMock()
        service.checkpoint_adapter.checkpointer.return_value.__aenter__.return_value = checkpoint
        service._load_resume_approval = AsyncMock(
            return_value=SimpleNamespace(
                decision_status="APPROVED",
                execution_status="NOT_STARTED",
                tool_identity="lit_save_paper_to_library",
            )
        )
        service._validate_resume_checkpoint = AsyncMock(
            return_value=(None, runtime.ResumeCheckpoint(config, completed_action=False))
        )
        service._transition_resume_to_running = AsyncMock(return_value=True)
        service._approval_resume_payload = AsyncMock(return_value={"decision": "APPROVED"})
        service.event_reader.latest_sequence = AsyncMock(return_value=3)
        await worker._resume_agent_run(
            None, run.id, run.waiting_approval_id, session_factory=case.factory
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [None, "biomed"])
@pytest.mark.parametrize("path", ["local", "stream", "worker", "resume"])
async def test_persisted_profile_reaches_tool_under_current_actor(case, path, profile):
    case.run.research_profile = profile
    await _execute(case, path)
    case.tool.assert_awaited_once()
    kwargs = case.tool.await_args.kwargs
    context = kwargs["context"]
    assert context.research_profile == profile
    assert context.user_id == str(case.run.created_by)
    if path in ("local", "stream"):
        # Drop stale grants and preserve any narrower scope on this request.
        assert context.permissions == {"agent_run", "tool_run"}
    else:
        assert context.permissions == case.current.permissions
    assert context.execution_origin == "API"
    assert kwargs["agent_version_id"] == case.run.agent_version_id
    assert case.graphs[0].run.thread_turn_id == case.run.thread_turn_id
    assert case.graphs[0].execution_owner_token == "owner"
    assert case.complete.await_args.kwargs["status"] == "SUCCEEDED"
    if path in ("worker", "stream"):
        event = case.recorder.arecord.await_args.args[0]
        assert event.type == runtime.AgentEventType.RUN_STARTED
        assert event.agent_version_id == str(case.run.agent_version_id)
        assert case.complete.await_args.kwargs["after_sequence"] == event.sequence


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["local", "stream", "worker", "resume"])
async def test_revoked_actor_never_dispatches(case, path):
    case.current.permissions = frozenset({"workspace_read"})
    await _execute(case, path)
    case.tool.assert_not_awaited()
    if path in ("worker", "resume"):
        assert case.run.failure_code == "RUN_ACTOR_ACCESS_REVOKED"
        assert case.run.status == "NEEDS_ATTENTION"
        assert not case.leases
    else:
        assert case.complete.await_args.kwargs["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
        assert case.complete.await_args.kwargs["status"] == "NEEDS_ATTENTION"


@pytest.mark.asyncio
async def test_evaluation_binding_and_budget_survive_actor_refresh(case):
    case.origin.return_value = "EVALUATION"
    budget = SimpleNamespace(case_id=uuid4(), attempt_budget=Mock())
    await case.service.execute_prepared_run(case.request, run_id=case.run.id, case_budget=budget)
    assert case.leases[0]["case_id"] == budget.case_id
    assert case.tool.await_args.kwargs["evaluation_agent_run_id"] == case.run.id
    assert case.tool.await_args.kwargs["context"].execution_origin == "EVALUATION"
    executor = case.graphs[0].service
    executor.model_attempt_budget_factory(case.run, 1)
    budget.attempt_budget.assert_called_once_with(case.run, 1, "owner")
    assert case.service.model_attempt_budget_factory is None


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [None, "biomed"])
async def test_worker_rechecks_access_after_queue_admission(case, monkeypatch, profile):
    case.run.research_profile = profile
    open_stream = case.service.open_stream

    async def revoke(context, **kwargs):
        assert context.research_profile == profile
        assert kwargs["detached"] is True
        case.current.permissions = frozenset()
        return await open_stream(context, **kwargs)

    monkeypatch.setattr(case.service, "open_stream", revoke)
    await _execute(case, "worker")
    case.tool.assert_not_awaited()
    assert case.complete.await_args.kwargs["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
    assert case.complete.await_args.kwargs["after_sequence"] == 1


@pytest.mark.asyncio
async def test_disabled_actor_cannot_use_stale_grants(case):
    case.current.active = False
    await _execute(case, "stream")
    case.tool.assert_not_awaited()
    assert case.complete.await_args.kwargs["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"


@pytest.mark.asyncio
async def test_approval_cannot_reuse_revoked_tool_grant(case, monkeypatch):
    case.current.permissions = frozenset({"agent_run", "workspace_read"})
    fail = AsyncMock()
    monkeypatch.setattr(case.service, "_fail_resume_safely", fail)
    await _execute(case, "resume")
    case.tool.assert_not_awaited()
    fail.assert_awaited_once()
    assert fail.await_args.args[-1] == "RUN_ACTOR_ACCESS_REVOKED"
    case.service._transition_resume_to_running.assert_not_awaited()
