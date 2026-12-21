"""Synthetic transaction boundaries for B05/B06."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import tool_adapter
from packages.evaluation.approval_adapter import ApprovalEvidence
from packages.evaluation.thread_adapter import ThreadProtection
from packages.threads.service import ThreadService
from packages.tools.actions import ActionExecutionResult, ActionRuntime
from packages.tools.runtime import PublishedToolResolver, ToolRuntime
from tests.unit import test_arch_approval_evidence
from tests.unit.test_eval_support_tool_scope import _case

pytestmark = pytest.mark.asyncio
approval_case = test_arch_approval_evidence.case


@pytest.mark.parametrize("configured", [False, True])
async def test_open_turn_cannot_insert_without_executor_reservation(configured):
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    thread = NS(id=uuid4())
    context = NS(workspace_id=str(uuid4()), user_id=str(uuid4()), permissions={"agent_run"})
    service = ThreadService(
        lambda: session, thread_protection=ThreadProtection() if configured else None
    )
    session.scalar.side_effect = [thread, thread, uuid4(), None]
    service._by_token = AsyncMock(return_value=None)
    with pytest.raises(AgentHubError) as rejected:
        await service.open_turn(context, thread.id, user_input="question", client_token="other")
    assert rejected.value.code == (
        "INTERACTIVE_CASE_EXECUTOR_REQUIRED" if configured else "THREAD_PROTECTION_UNAVAILABLE"
    )
    service._by_token.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("rebound", [False, True])
@pytest.mark.parametrize("write", [True, False])
async def test_result_never_moves_to_another_case(monkeypatch, rebound, write):
    session, binding, request = _case(write=write)
    binding.policy_hash = "frozen"
    session.commit = AsyncMock()
    session.scalar.side_effect = [binding, "SANDBOX", None, binding, None]
    session.execute.return_value.all.return_value = [
        (
            binding.case_result_id,
            binding.experiment_run_id,
            binding.policy_version_id,
            binding.policy_version_id,
        )
    ]
    factory = Mock()
    factory.return_value.__aenter__ = AsyncMock(return_value=session)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    permit = NS(decision="ALLOW", reason_code="allowed", permit_id=str(uuid4()))
    monkeypatch.setattr(
        tool_adapter.EvaluationDispatchGuard, "decide", AsyncMock(return_value=permit)
    )
    monkeypatch.setattr(tool_adapter, "consume_dispatch_permit", AsyncMock())

    async def send(*args, **kwargs):
        if rebound:
            binding.case_result_id = uuid4()
        return ActionExecutionResult.unknown_outcome()

    if write:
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
    else:
        request.context.permissions = {"tool_run"}
        monkeypatch.setattr(
            PublishedToolResolver, "resolve", AsyncMock(return_value=request.definition)
        )
        customer = NS(customer_ref=request.arguments["customer_ref"], name="synthetic", email=None)

        def lookup(statement):
            if rebound:
                binding.case_result_id = uuid4()
            return customer

        responses = iter([binding, "SANDBOX", None, lookup, binding, None])

        def scalar(statement):
            value = next(responses)
            return value(statement) if callable(value) else value

        session.scalar.side_effect = scalar
        result = await ToolRuntime(
            session_factory=factory, tool_policy=tool_adapter.ToolPolicy()
        ).execute(
            context=request.context,
            agent_version_id=uuid4(),
            tool_identity="query_customer",
            arguments=request.arguments,
            tool_call_id="read",
            evaluation_agent_run_id=request.agent_run_id,
        )
        assert result.data["name"] == "synthetic"
    facts = [call.args[0] for call in session.add.call_args_list]
    assert facts[0].kind == "TOOL_DISPATCH"
    assert [fact.kind for fact in facts[1:]] == ([] if rebound else ["TOOL_RESULT"])
    if not rebound:
        assert facts[1].payload_safe_json["result_status"] == (
            "UNKNOWN_OUTCOME" if write else "SUCCESS"
        )


async def test_late_frozen_binding_cannot_be_classified_as_legacy(approval_case):
    scenario = approval_case
    scenario.session.scalar.side_effect = [None, None, scenario.binding, scenario.version]
    with pytest.raises(AgentHubError) as rejected:
        await ApprovalEvidence().resolve(scenario.session, **scenario.keys)
    assert rejected.value.code == "EVALUATION_BINDING_CORRUPT"


async def test_budgeted_opening_checks_reservation_before_replay():
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    thread, actor, case_id = NS(id=uuid4()), uuid4(), uuid4()
    context = NS(
        workspace_id=str(uuid4()), user_id=str(actor), permissions={"agent_run", "evaluation_run"}
    )
    service = ThreadService(lambda: session, thread_protection=ThreadProtection())
    session.scalar.side_effect = [thread, thread, case_id, case_id, None, 1]
    turn = await service.open_turn(
        context, thread.id, user_input="question", client_token="reserved"
    )
    assert turn.sequence == 1
    query = session.scalar.await_args_list[3].args[0].compile()
    assert {case_id, actor, "reserved", "RESERVED"} <= set(
        v for v in query.params.values() if not isinstance(v, list)
    )
    assert "input_hash" in str(query)


@pytest.mark.parametrize("write", [False, True])
async def test_api_context_cannot_suppress_explicit_evaluation_identity(write):
    _, _, request = _case(write=write)
    request.context.execution_origin = "API"
    runtime = (ActionRuntime if write else ToolRuntime)(session_factory=Mock())
    assert runtime._requires_policy(request.context, request.agent_run_id)
    with pytest.raises(AgentHubError) as rejected:
        await runtime._evaluation_pep(request)
    assert rejected.value.code == "EVALUATION_BINDING_CORRUPT"
    runtime.session_factory.assert_not_called()
