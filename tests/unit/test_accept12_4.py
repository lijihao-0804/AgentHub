"""Synthetic dispatch/receipt races for F06 and F07."""

from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.runtime_service import AgentRunService
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import run_adapter, tool_adapter
from packages.evaluation.policy import binding as policy
from packages.tools.actions import ActionExecutionResult, ActionRuntime
from packages.tools.contracts import ToolSourceKind
from tests.unit.test_eval_support_tool_scope import _case

pytestmark = pytest.mark.asyncio


async def test_binding_marks_only_matching_run_in_callers_transaction(monkeypatch):
    session = AsyncMock()
    session.add = Mock()
    workspace, run = uuid4(), uuid4()
    version = NS(status="PUBLISHED", policy_hash="frozen")
    monkeypatch.setattr(policy, "_load_version", AsyncMock(return_value=version))
    monkeypatch.setattr(policy, "_version_is_intact", lambda _: True)
    async def binding_after_origin_lock(*args, **kwargs):
        session.scalar.assert_awaited_once()
        statement = session.scalar.await_args.args[0].compile()
        assert "FOR UPDATE" in str(statement)
        assert "agent_runs.is_evaluation IS false" in str(statement)
        assert {workspace, run} <= set(statement.params.values())
        assert kwargs["lock"] is True
        return None

    monkeypatch.setattr(policy, "load_binding", binding_after_origin_lock)
    await policy.create_or_get_binding(
        session,
        workspace_id=workspace,
        agent_run_id=run,
        experiment_run_id=uuid4(),
        policy_version_id=uuid4(),
    )
    session.execute.assert_awaited_once()
    sql = session.execute.await_args.args[0].compile()
    assert "UPDATE agent_runs SET is_evaluation" in str(sql)
    assert {workspace, run, True} <= set(sql.params.values())
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("change", ["attach", "detach", "replace", "fence", "stable"])
@pytest.mark.parametrize("model", [True, False])
async def test_receipt_scope(monkeypatch, change, model):
    session, binding, request = _case()
    binding.policy_hash = "frozen"
    link = policy._CaseLink(
        binding.case_result_id, binding.experiment_run_id, binding.policy_version_id
    )
    binding.case_result_id = None
    binding.environment_instance_id = None
    links = AsyncMock(return_value=None if change == "attach" else link)
    facts = AsyncMock()
    adapter = run_adapter if model else tool_adapter
    monkeypatch.setattr(adapter, "linked_experiment", links)
    monkeypatch.setattr(adapter, "EvidenceService", Mock(return_value=NS(record_fact=facts)))
    if model:
        monkeypatch.setattr(adapter, "load_binding", AsyncMock(return_value=binding))
        monkeypatch.setattr(policy, "_validated_version", AsyncMock())
        port = run_adapter.RunGovernance()
        keys = dict(
            workspace_id=binding.workspace_id,
            run_id=binding.agent_run_id,
            actor_id=binding.principal_id,
        )
        scope = await port.model_dispatch_scope(session, **keys)
        pending = port.record_model_attempt(
            session,
            **keys,
            dispatch_scope=scope,
            sequence_number=1,
            kind="MODEL",
            status="SUCCEEDED",
            actor_role="AGENT",
            inference_origin="MOCK",
        )
    else:
        monkeypatch.setattr(adapter, "_current_binding", AsyncMock(return_value=binding))
        permit = NS(decision="ALLOW", reason_code="allowed", permit_id=str(uuid4()))
        monkeypatch.setattr(
            adapter.EvaluationDispatchGuard, "decide", AsyncMock(return_value=permit)
        )
        monkeypatch.setattr(adapter, "consume_dispatch_permit", AsyncMock())
        knowledge = AsyncMock()
        monkeypatch.setattr(adapter.collector, "record_knowledge_fact", knowledge)
        port = adapter.ToolPolicy()
        decision = await port.authorize(session, request)
        facts.reset_mock()
        pending = port.record_result(
            session,
            replace(request, evidence_scope=decision.evidence_scope),
            status="UNKNOWN_OUTCOME",
            simulated=False,
            knowledge_count=1,
        )
    links.return_value = None if change == "detach" else link
    if change == "replace":
        links.return_value = link._replace(case_id=uuid4())
    if change == "fence":
        binding.lease_fence += 1
    if change == "stable":
        await pending
        facts.assert_awaited_once()
        assert facts.await_args.kwargs["case_result_id"] == link.case_id
    else:
        with pytest.raises(AgentHubError) as error:
            await pending
        assert error.value.code == "EVALUATION_BINDING_CORRUPT"
        facts.assert_not_awaited()
        if not model:
            knowledge.assert_not_awaited()


@pytest.mark.parametrize("auxiliary", [False, True])
async def test_late_link_rolls_back_graph_step_and_evidence(monkeypatch, auxiliary):
    _, binding, request = _case()
    binding.policy_hash = "frozen"
    case = binding.case_result_id
    binding.case_result_id = None
    session = AsyncMock()
    session.add = Mock()
    session.__aenter__.return_value = session
    service = AgentRunService(
        lambda: session, run_governance=run_adapter.RunGovernance(), summary_request_counter=None
    )
    graph = _AgentRunGraph(service, request.context, NS(id=request.agent_run_id))
    monkeypatch.setattr(run_adapter, "load_binding", AsyncMock(return_value=binding))
    monkeypatch.setattr(policy, "_validated_version", AsyncMock())
    links = AsyncMock(return_value=None)
    monkeypatch.setattr(run_adapter, "linked_experiment", links)
    facts = AsyncMock()
    monkeypatch.setattr(run_adapter, "EvidenceService", Mock(return_value=NS(record_fact=facts)))
    step = await graph._model_receipt_step()
    links.return_value = policy._CaseLink(
        case, binding.experiment_run_id, binding.policy_version_id
    )
    with pytest.raises(AgentHubError) as error:
        if auxiliary:
            attempt = dict(
                attempt_status="SUCCEEDED", provider="fake", model="test", source="test", usage={}
            )
            await graph._record_auxiliary_attempts([attempt], step)
        else:
            await step("MODEL", "SUCCEEDED", {"provider": "fake"})
    assert error.value.code == "EVALUATION_BINDING_CORRUPT"
    facts.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_lost_independent_case_keeps_unknown_write_without_retry(monkeypatch):
    session, binding, request = _case(write=True)
    binding.policy_hash = "frozen"
    session.commit = AsyncMock()
    session.scalar.side_effect = [binding, "SANDBOX", None, binding, None]
    link = policy._CaseLink(
        binding.case_result_id, binding.experiment_run_id, binding.policy_version_id
    )
    links = AsyncMock(return_value=link)
    monkeypatch.setattr(tool_adapter, "linked_experiment", links)
    permit = NS(decision="ALLOW", reason_code="allowed", permit_id=str(uuid4()))
    monkeypatch.setattr(
        tool_adapter.EvaluationDispatchGuard, "decide", AsyncMock(return_value=permit)
    )
    monkeypatch.setattr(tool_adapter, "consume_dispatch_permit", AsyncMock())
    factory = Mock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)

    async def send(*args, **kwargs):
        links.return_value = None
        return ActionExecutionResult.unknown_outcome()

    execute = AsyncMock(side_effect=send)
    runtime = ActionRuntime(
        session_factory=factory,
        tool_policy=tool_adapter.ToolPolicy(),
        registry=NS(resolve_for=lambda _: NS(execute=execute)),
    )
    result = await runtime.execute(
        request.context,
        request.definition,
        dict(request.arguments),
        idempotency_key=request.execution_id,
        evaluation_agent_run_id=request.agent_run_id,
    )
    assert result.status.value == "UNKNOWN_OUTCOME"
    execute.assert_awaited_once()
    assert links.await_count == 2
    assert [call.args[0].kind for call in session.add.call_args_list] == ["TOOL_DISPATCH"]


@pytest.mark.parametrize(
    "name,selector,cap,expected",
    [
        ("create_ticket", "onyx_v1", None, False),
        ("search_knowledge", None, None, False),
        ("search_knowledge", "onyx_v1", 0, False),
        ("search_knowledge", "onyx_v1", None, True),
        ("search_knowledge", "complementary_v1", None, True),
        ("search_knowledge", "tier3_adaptive", None, True),
        ("search_knowledge", "per_hop_rerank", None, True),
    ],
)
async def test_only_selector_batches_capture_model_identity(name, selector, cap, expected):
    graph = _AgentRunGraph(NS(), NS(execution_origin="EVALUATION"), NS())
    graph._model_receipt_step = AsyncMock()
    definition = NS(
        source_kind=ToolSourceKind.BUILTIN, retrieval_config={"evidence_set_selector": selector}
    )
    state = {
        "tool_definitions": {"search_knowledge": definition},
        "runtime": {"max_cost_micro_usd": cap},
    }
    calls = [{"name": "query_customer"}, {"name": name}]
    step = await graph._auxiliary_receipt_step(state, iter(calls))
    if expected:
        graph._model_receipt_step.assert_awaited_once_with()
        assert step is graph._model_receipt_step.return_value
    else:
        graph._model_receipt_step.assert_not_awaited()
        assert step == graph.step
