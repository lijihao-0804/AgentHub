"""Exercise the evaluation worker composition with in-memory boundaries."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, sentinel
from uuid import uuid4

import pytest

from apps.worker.tasks import evaluation as worker
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.approvals.contracts import ApprovalDecisionStatus
from packages.core.config.settings import Settings
from packages.core.execution_context.models import (
    OrganizationContext,
    WorkspaceExecutionContext,
)
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.pricing_adapter import SnapshotPricing
from packages.evaluation.run_adapter import RunGovernance
from packages.evaluation.thread_adapter import ThreadProtection
from packages.evaluation.tool_adapter import ToolPolicy


async def _build(monkeypatch, factory):
    settings = Settings(
        environment="test",
        process_role="worker",
        evaluation_case_budget_attestations_path=None,
        summary_deepseek_v41_tokenizer_path=None,
        _env_file=None,
    )
    monkeypatch.setattr(worker, "worker_quotas", lambda _: None)
    monkeypatch.setattr(worker, "production_retrieval_components", lambda _: sentinel.components)
    monkeypatch.setattr(worker, "LangGraphCheckpointAdapter", lambda _: sentinel.checkpoint)
    router = await worker._build_driver(settings, factory, judge=sentinel.judge)
    return router, settings


@pytest.mark.asyncio
async def test_worker_shares_runtime_and_gateway_without_learning(monkeypatch):
    factory = Mock(side_effect=AssertionError("unexpected session"))
    gateway = Mock(return_value=sentinel.gateway)
    monkeypatch.setattr(worker, "_production_model_gateway", gateway)
    router, settings = await _build(monkeypatch, factory)
    driver = router.runtime_driver
    service = driver.agent_run_service
    interactive = router.interactive_driver
    assert isinstance(service, worker.AgentRunService)
    assert service.session_factory is factory
    assert isinstance(service.run_governance, RunGovernance)
    assert isinstance(service.snapshot_pricing, SnapshotPricing)
    assert isinstance(service.approval_service.approval_evidence, ApprovalEvidence)
    assert isinstance(service.tool_runtime.tool_policy, ToolPolicy)
    assert service.action_runtime.tool_policy is service.tool_runtime.tool_policy
    assert service.checkpoint_adapter is sentinel.checkpoint
    assert driver.judge is sentinel.judge
    assert driver.retriever.components is sentinel.components
    assert driver.retriever.session_factory is factory
    assert driver.retriever.trace_sink is service.trace_sink is service.tool_runtime.trace_sink
    assert isinstance(service.trace_sink, worker.ProductionTraceSink)
    assert isinstance(service.approval_service, worker.ApprovalService)
    mcp = service.tool_runtime.mcp_handler.__self__
    assert isinstance(mcp, worker.McpToolExecutor)
    assert service.action_runtime.registry._mcp_executor.executor is mcp
    assert interactive.scenarios is router.scenario_driver.scenarios
    assert interactive.scenarios.runtime is service
    assert isinstance(interactive.scenarios.threads.thread_protection, ThreadProtection)
    for scenario in (interactive, router.scenario_driver):
        assert scenario.context_factory is driver.context_factory
        assert scenario.approval_context_factory == driver.approval_context_factory
    assert router.prefix_driver.context_factory is driver.context_factory

    gateway.assert_not_called()
    for build_gateway in (
        service.model_gateway_factory,
        router.prefix_driver.model_gateway_factory,
        interactive.slot_gateway_factory,
        interactive.simulator_gateway_factory,
    ):
        assert build_gateway(sentinel.session) is sentinel.gateway
        gateway.assert_called_once_with(
            sentinel.session, settings=settings, trace_sink=service.trace_sink
        )
        gateway.reset_mock()

    assert service.memory_writer is None
    assert service.terminal_observer is None
    await service.memory_selector.touch(workspace_id=uuid4(), memory_ids=[uuid4()])
    factory.assert_not_called()


@pytest.mark.asyncio
async def test_worker_prepares_executes_and_resumes_as_original_principal(monkeypatch):
    run = SimpleNamespace(
        id=uuid4(), created_by=uuid4(), workspace_id=uuid4(), execution_policy_version_id=uuid4()
    )
    approval = SimpleNamespace(id=uuid4())
    session = AsyncMock()
    session.scalar.return_value = approval
    actor = AsyncMock(return_value=sentinel.approver)
    monkeypatch.setattr(worker.EvaluationApprovalActorProvider, "context_for", actor)
    monkeypatch.setattr("packages.evaluation.policy.binding.create_or_get_binding", AsyncMock())
    monkeypatch.setattr(
        "packages.evaluation.evidence.collector.record_environment_fact", AsyncMock()
    )
    router, _ = await _build(monkeypatch, lambda: nullcontext(session))
    driver = router.runtime_driver
    service = driver.agent_run_service

    principal = worker.PrincipalContext(
        request_id=f"evaluation:{run.id}",
        trace_id=f"evaluation:{run.id}",
        user_id=str(run.created_by),
    )
    base = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=principal, organization_id="org", org_role="member"
        ),
        workspace_id=str(run.workspace_id),
        permissions=frozenset({"run"}),
    )
    access = AsyncMock(return_value=SimpleNamespace(context=base))
    monkeypatch.setattr(worker.TenantService, "get_workspace_access", access)
    legacy = SimpleNamespace(**{**vars(run), "execution_policy_version_id": None})
    assert await driver.context_factory(legacy) is base
    context = base.model_copy(update={"execution_origin": "EVALUATION"})
    assert await driver.context_factory(run) == context
    access.reset_mock()

    class ResumeReached(Exception):
        """Stop before persisted result projection."""

    run_id = uuid4()
    prepare = AsyncMock(return_value=SimpleNamespace(id=run_id))
    execute = AsyncMock(return_value=SimpleNamespace(status="WAITING_APPROVAL", run_id=run_id))
    decide = AsyncMock()
    resume = AsyncMock(side_effect=ResumeReached)
    monkeypatch.setattr(service, "prepare_run", prepare)
    monkeypatch.setattr(service, "execute_prepared_run", execute)
    monkeypatch.setattr(service.approval_service, "decide", decide)
    monkeypatch.setattr(service, "resume", resume)
    variant = SimpleNamespace(
        agent_version_id=uuid4(), effective_knowledge_snapshots=[], effective_wiki_publications=[]
    )
    item = SimpleNamespace(
        category="APPROVAL", input={"request": "test"}, expected={"decision": "DENIED"}
    )
    case = await router.prepare(run=run, variant=variant, item=item)
    access.assert_awaited_once_with(session, principal=principal, workspace_id=run.workspace_id)
    prepare.assert_awaited_once()
    assert prepare.await_args.args == (context,)
    assert prepare.await_args.kwargs["agent_version_id"] == variant.agent_version_id
    assert case.agent_run_id == run_id
    graph = _AgentRunGraph(service, context, SimpleNamespace(id=run_id))
    assert graph._summary_job_service({})._require_pricing() is service.snapshot_pricing
    execute.assert_not_awaited()
    with pytest.raises(ResumeReached):
        await case.execute()
    execute.assert_awaited_once_with(context, run_id=run_id)
    actor.assert_awaited_once_with(run)
    decide.assert_awaited_once_with(
        sentinel.approver, approval.id, decision=ApprovalDecisionStatus.DENIED
    )
    resume.assert_awaited_once_with(context, run_id=run_id, approval_id=approval.id)
