"""Direct production service construction at API and scripted evaluation boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import SecretStr

from apps.api.routes import agents, approvals, threads
from apps.worker.tasks import approval_notifications
from packages.agent_runtime.runtime import AgentRunExecutionOverrides
from packages.approvals import ApprovalDecisionStatus, ApprovalService
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.release_adapter import ReleaseQualification
from packages.evaluation.scenario_driver import ScriptedScenarioDriver
from packages.evaluation.thread_adapter import ThreadProtection
from packages.threads.service import ThreadService


@pytest.mark.asyncio
async def test_notification_worker_passes_approval_evidence_to_delivery():
    settings = SimpleNamespace(
        testing=False,
        approval_webhook_enabled=True,
        approval_webhook_workspace_id=uuid4(),
        approval_webhook_url=SecretStr("https://example.com/approval"),
        approval_webhook_secret=SecretStr("x" * 32),
    )
    factory = MagicMock()
    with (
        patch.object(approval_notifications, "get_settings", return_value=settings),
        patch.object(approval_notifications, "run_in_worker_runtime") as runtime,
        patch.object(approval_notifications, "deliver_notifications", autospec=True) as deliver,
    ):
        approval_notifications.notify_pending_approvals.run()
        runtime.assert_called_once()
        assert runtime.call_args.kwargs["settings"] is settings
        await runtime.call_args.args[0](factory)

    deliver.assert_awaited_once()
    passed_factory, hook = deliver.await_args.args
    assert passed_factory is factory
    assert hook.workspace_id == settings.approval_webhook_workspace_id
    assert isinstance(deliver.await_args.kwargs["approval_evidence"], ApprovalEvidence)


def test_release_api_installs_qualification():
    service = agents._release_service()
    assert isinstance(service._qualification(), ReleaseQualification)


@pytest.mark.asyncio
async def test_approval_api_decides_then_resumes_cached_runtime():
    factory = MagicMock()
    settings = SimpleNamespace(workspace_quotas=None)
    runtime = SimpleNamespace(session_factory=factory, resume=AsyncMock())
    runtime.resume.return_value = SimpleNamespace(status="SUCCEEDED")
    state = SimpleNamespace(
        db_session_factory=factory, settings=settings, agent_run_service=runtime
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    context = object()
    row = SimpleNamespace(id=uuid4(), run_id=uuid4())
    refreshed = SimpleNamespace(id=row.id, run_id=row.run_id)
    with (
        patch.object(ApprovalService, "decide_batch", autospec=True) as decide,
        patch.object(ApprovalService, "list_for_run", autospec=True) as reload_rows,
        patch.object(approvals.ApprovalInboxResponse, "for_reader") as render,
    ):
        decide.return_value = ([row], row.id, "WAITING_APPROVAL")
        reload_rows.return_value = [refreshed]
        render.return_value = approvals.ApprovalInboxResponse.model_construct()
        result = await approvals.approve_approval(uuid4(), row.id, request, context)

    service = decide.await_args.args[0]
    assert service.session_factory is factory
    assert service.settings is settings
    assert isinstance(service.approval_evidence, ApprovalEvidence)
    decide.assert_awaited_once_with(
        service, context, [row.id], decision=ApprovalDecisionStatus.APPROVED, reason=None
    )
    runtime.resume.assert_awaited_once_with(context, run_id=row.run_id, approval_id=row.id)
    reload_rows.assert_awaited_once_with(service, context, row.run_id)
    render.assert_called_once_with(refreshed, context)
    assert result.run_status == "SUCCEEDED"


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True])
async def test_thread_api_uses_runtime_factory_and_dispatches_once(monkeypatch, recover):
    context, thread_id = object(), uuid4()
    run = SimpleNamespace(id=uuid4(), agent_version_id=uuid4(), status="RUNNING")
    turn = SimpleNamespace(
        id=uuid4(), user_input="hello", agent_version_id=run.agent_version_id, agent_run_id=None
    )
    runtime = SimpleNamespace(
        session_factory=MagicMock(),
        prepare_run=AsyncMock(return_value=run),
        execute_prepared_run=AsyncMock(return_value=SimpleNamespace(run_id=run.id)),
    )
    state = SimpleNamespace(db_session_factory=MagicMock(), agent_run_service=runtime)
    service = threads._service(SimpleNamespace(app=SimpleNamespace(state=state)))
    assert isinstance(service, ThreadService)
    assert service.session_factory is runtime.session_factory
    assert service.run_service is runtime
    assert isinstance(service.thread_protection, ThreadProtection)
    monkeypatch.setattr(
        service, "resolve_agent_version", AsyncMock(return_value=(uuid4(), run.agent_version_id))
    )
    monkeypatch.setattr(service, "open_submission", AsyncMock(return_value=(turn, None)))
    monkeypatch.setattr(service, "_turn_run", AsyncMock(return_value=run if recover else None))
    attach = AsyncMock()
    monkeypatch.setattr(service, "attach_run", attach)

    result = await service.submit_turn(context, thread_id, user_input="hello", client_token="t")

    assert result.reused is recover
    assert result.run_id == run.id
    if recover:
        runtime.prepare_run.assert_not_awaited()
    else:
        runtime.prepare_run.assert_awaited_once_with(
            context,
            agent_version_id=run.agent_version_id,
            input_text="hello",
            thread_id=thread_id,
            thread_turn_id=turn.id,
        )
    attach.assert_awaited_once_with(context, turn_id=turn.id, run_id=run.id)
    runtime.execute_prepared_run.assert_awaited_once_with(context, run_id=run.id)


@pytest.mark.asyncio
async def test_scenario_driver_uses_pinned_runtime_for_first_turn_and_resume(monkeypatch):
    context = SimpleNamespace(
        workspace_id=str(uuid4()), execution_origin="EVALUATION", permissions={"evaluation_run"}
    )
    approver = SimpleNamespace(workspace_id=context.workspace_id)
    version = SimpleNamespace(id=uuid4(), agent_id=uuid4(), resolved_spec_hash="a" * 64)
    thread = SimpleNamespace(id=uuid4())
    snapshots = [{"snapshot_id": str(uuid4())}]
    wiki = [{"publication_id": str(uuid4())}]
    run = SimpleNamespace(
        id=uuid4(),
        thread_id=thread.id,
        agent_version_id=version.id,
        input_text="hello",
        resolved_spec_hash=version.resolved_spec_hash,
        effective_knowledge_snapshots=snapshots,
        effective_wiki_publications=wiki,
        status="RUNNING",
    )
    turn = SimpleNamespace(id=uuid4(), thread_id=thread.id, agent_run_id=run.id, user_input="hello")
    approval = SimpleNamespace(id=uuid4())
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.scalar = AsyncMock(side_effect=[version, run, turn, None, approval])
    session.get = AsyncMock(
        return_value=SimpleNamespace(
            **{**vars(run), "status": "SUCCEEDED"},
            failure_code=None,
            final_output="ok",
            total_input_tokens=1,
            total_output_tokens=1,
            total_cached_tokens=0,
            total_cost_amount=None,
            cost_currency=None,
        )
    )
    runtime = SimpleNamespace(
        session_factory=factory,
        approval_service=SimpleNamespace(decide=AsyncMock()),
        prepare_run=AsyncMock(return_value=run),
        execute_prepared_run=AsyncMock(
            return_value=SimpleNamespace(run_id=run.id, status="WAITING_APPROVAL")
        ),
        resume=AsyncMock(return_value=SimpleNamespace(run_id=run.id, status="SUCCEEDED")),
    )
    driver = ScriptedScenarioDriver(runtime, driver_kind="runtime")
    assert driver.runtime is runtime
    assert isinstance(driver.threads, ThreadService)
    assert driver.threads.session_factory is factory
    assert driver.threads.run_service is runtime
    assert isinstance(driver.threads.thread_protection, ThreadProtection)
    run.thread_turn_id = turn.id
    session.commit = AsyncMock()
    create = AsyncMock(return_value=thread)
    record_turn = AsyncMock(return_value=(turn, True))
    monkeypatch.setattr(driver.threads, "create_thread", create)
    monkeypatch.setattr(driver.threads, "_record_turn", record_turn)

    result = await driver.execute(
        context,
        case_id="case",
        agent_version_id=version.id,
        user_turns=["hello"],
        knowledge_snapshots=snapshots,
        wiki_publications=wiki,
        approval_decisions=["APPROVED"],
        approval_context=approver,
    )

    instance = result["instance_id"]
    create.assert_awaited_once_with(
        context,
        agent_id=version.agent_id,
        title=f"evaluation-{instance}",
        kind="support",
        thread_id=None,
    )
    record_turn.assert_awaited_once_with(
        context,
        thread.id,
        user_input="hello",
        client_token=f"{instance}:0",
        agent_version_id=version.id,
        turn_session=session,
    )
    runtime.prepare_run.assert_awaited_once_with(
        context,
        agent_version_id=version.id,
        input_text="hello",
        thread_id=thread.id,
        thread_turn_id=turn.id,
        turn_session=session,
        execution_overrides=AgentRunExecutionOverrides.for_evaluation(
            snapshots, wiki_publications=wiki
        ),
    )
    assert turn.agent_run_id == run.id
    session.commit.assert_awaited_once()
    runtime.execute_prepared_run.assert_awaited_once_with(context, run_id=run.id)
    runtime.approval_service.decide.assert_awaited_once_with(
        approver, approval.id, decision=ApprovalDecisionStatus.APPROVED
    )
    runtime.resume.assert_awaited_once_with(context, run_id=run.id, approval_id=approval.id)
    assert result["execution_complete"]
