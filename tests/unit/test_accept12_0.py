from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from apps.worker.tasks import evaluation as worker
from packages.agent_runtime.completed_action_recovery import ResumeCheckpoint
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import OrganizationContext, WorkspaceExecutionContext
from tests.unit.test_arch_eval_composition import _build
from tests.unit.test_arch_run_composition import ordinary as ordinary
from tests.unit.test_memory_delivery_attribution import _admit, _memories

pytestmark = pytest.mark.asyncio


def _actor(workspace, permissions):
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=worker.PrincipalContext(request_id="r", trace_id="t", user_id=str(uuid4())),
            organization_id="org",
            org_role="member",
        ),
        workspace_id=str(workspace),
        permissions=permissions,
    )


@pytest.mark.parametrize("origin", ["EVALUATION", "API"])
async def test_ordinary_resume_memory(ordinary, monkeypatch, origin):
    service, _, factory = ordinary
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        agent_version_id=uuid4(),
        status="WAITING_APPROVAL",
        waiting_approval_id=uuid4(),
        is_evaluation=False,
    )
    actor = _actor(run.workspace_id, {"agent_run"})
    session = AsyncMock()
    session.scalar.side_effect = [run, True, None, True]
    factory.return_value = nullcontext(session)
    monkeypatch.setattr(
        "packages.agent_runtime.runtime_service.RunEventRecorder.aclose", AsyncMock()
    )
    adapter = service.checkpoint_adapter
    pinned = adapter.config_for_checkpoint(
        run.workspace_id, run.id, checkpoint_id="approved-step", checkpoint_ns=""
    )
    saver = AsyncMock()
    saver.aget_tuple.return_value = SimpleNamespace(config=pinned)
    monkeypatch.setattr(adapter, "checkpointer", lambda: nullcontext(saver))
    monkeypatch.setattr(service.run_governance, "restore_origin", AsyncMock(return_value=origin))
    run.created_by = actor.user_id

    monkeypatch.setattr(
        worker.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=actor)),
    )
    for method, value in {
        "_load_resume_approval": SimpleNamespace(decision_status="APPROVED"),
        "_validate_resume_checkpoint": (None, ResumeCheckpoint(pinned, False)),
        "_resume_required_permissions": {"agent_run"},
        "_transition_resume_to_running": True,
        "_approval_resume_payload": {"approval_id": str(run.waiting_approval_id)},
        "_frozen_wiki_publications_intact": True,
        "_complete_run": object(),
    }.items():
        monkeypatch.setattr(service, method, AsyncMock(return_value=value))
    monkeypatch.setattr(service.event_reader, "latest_sequence", AsyncMock(return_value=3))
    memory = _memories()[1]
    admission = _admit((memory,))

    async def invoke(graph, *args, **kwargs):
        assert graph.context.execution_origin == origin
        await graph._touch_admitted_memories({"memory_ids": (memory.id,)}, admission)
        return {}

    monkeypatch.setattr(_AgentRunGraph, "invoke", invoke)
    await service._resume_owned(actor, run_id=run.id, approval_id=run.waiting_approval_id)
    assert session.execute.await_count == session.commit.await_count == int(origin == "API")
    if origin == "API":
        assert "UPDATE workspace_memories" in str(session.execute.await_args.args[0])


@pytest.mark.parametrize("origin", ["EVALUATION", "API"])
async def test_script_permission_before_creation(monkeypatch, origin):
    factory = Mock(side_effect=AssertionError("unexpected database access"))
    router, _ = await _build(monkeypatch, factory)
    driver = router.scenario_driver
    workspace = uuid4()
    actor = _actor(workspace, {"agent_run"}).model_copy(update={"execution_origin": origin})
    driver.context_factory = AsyncMock(return_value=actor)
    driver.fixture_factory = AsyncMock(side_effect=AssertionError("fixture created"))
    run = SimpleNamespace(workspace_id=workspace, execution_policy_version_id=uuid4())
    item = SimpleNamespace(category="MULTI_STEP", input={}, expected={})
    args = dict(agent_version_id=uuid4(), knowledge_snapshots=[])
    for operation in (
        lambda: driver.prepare(run=run, variant=None, item=item),
        lambda: driver.scenarios.prepare_first(actor, first_input="hello", **args),
        lambda: driver.scenarios.execute(actor, case_id="c", user_turns=["hello"], **args),
    ):
        with pytest.raises(AgentHubError, match="Evaluation permission"):
            await operation()
    driver.fixture_factory.assert_not_awaited()
    factory.assert_not_called()


async def test_worker_rechecks_grants_in_fixture_session(monkeypatch):
    session = AsyncMock()
    session.add = Mock()
    router, settings = await _build(monkeypatch, lambda: nullcontext(session))
    workspace = uuid4()
    monkeypatch.setattr(settings, "evaluation_sandbox_workspace_ids", frozenset({workspace}))
    actor = _actor(workspace, {"evaluation_run"}).model_copy(
        update={"execution_origin": "EVALUATION"}
    )
    revoked = actor.model_copy(update={"permissions": frozenset({"agent_run"})})
    access = AsyncMock(return_value=SimpleNamespace(context=revoked))
    monkeypatch.setattr(worker.TenantService, "get_workspace_access", access)
    with pytest.raises(AgentHubError) as error:
        await router.scenario_driver.fixture_factory(actor)
    assert error.value.status_code == 403
    access.assert_awaited_once_with(
        session, principal=actor.organization.principal, workspace_id=workspace
    )
    session.add.assert_not_called()
    session.commit.assert_not_awaited()

    access.return_value = SimpleNamespace(
        context=actor.model_copy(update={"execution_origin": "API"})
    )
    await router.scenario_driver.fixture_factory(actor)
    session.add.assert_called_once()
    assert session.add.call_args.args[0].workspace_id == workspace
    session.commit.assert_awaited_once()


async def test_formal_script_requires_origin_even_with_grant(monkeypatch):
    router, _ = await _build(monkeypatch, Mock())
    driver = router.scenario_driver
    workspace = uuid4()
    actor = _actor(workspace, {"evaluation_run"})
    driver.context_factory = AsyncMock(return_value=actor)
    driver.fixture_factory = AsyncMock()
    run = SimpleNamespace(
        workspace_id=workspace, created_by=actor.user_id, execution_policy_version_id=uuid4()
    )
    with pytest.raises(AgentHubError, match="Evaluation origin"):
        await driver.prepare(run=run, variant=None, item=None)
    driver.fixture_factory.assert_not_awaited()

    interactive = router.interactive_driver
    interactive.context_factory = AsyncMock(return_value=actor)
    interactive.environment_factory = Mock()
    with pytest.raises(AgentHubError, match="Evaluation origin"):
        await interactive.prepare(
            run=run, variant=None, item=SimpleNamespace(category="INTERACTIVE")
        )
    interactive.environment_factory.assert_not_called()
