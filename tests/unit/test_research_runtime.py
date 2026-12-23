"""Offline research integration with the real gateway retry loop and fake provider."""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.research_subagents import delegate_research_subtasks_definition
from packages.agent_runtime.runtime_projection import _aggregate_usage
from packages.model_gateway.contracts import (
    PROVIDER_EGRESS_POLICY_VERSION,
    CostEstimate,
    ModelCapabilities,
    ModelResponse,
    ModelToolCall,
    ModelUsage,
    ProviderEgress,
    ResolvedModelExecutionPlan,
    RetryPolicy,
)
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.run_budget_adapter import (
    AttemptCostUpperBound,
    ModelAttemptBudgetReservation,
)
from packages.tools.contracts import ToolResult

pytestmark = pytest.mark.asyncio
TASK = {
    "role": "paper_reader",
    "objective": "Find results",
    "must_include": ["year"],
    "scope": "2020",
}
ARGS = {"subtasks": [TASK]}
RESPONSE = ModelResponse(
    "done",
    "fake",
    "fake",
    usage=ModelUsage(7, 4, 11),
    cost_estimate=CostEstimate(Decimal("0.02"), "USD"),
)


def _prepare_fake_execution(context, plan, request=None, *, operation="generate"):
    # PG fixtures replace the run and context after harness construction.
    # Bind the selected worker/fallback chain without mutating its frozen plan.
    workspace_id = UUID(context.workspace_id)
    chain = tuple(
        profile
        if profile.workspace_id == workspace_id
        else NS(**{**vars(profile), "workspace_id": workspace_id})
        for profile in plan.chain
    )
    credentials = {
        profile.id: NS(
            id=profile.provider_credential_id,
            workspace_id=workspace_id,
            provider=profile.provider,
            base_url=None,
        )
        for profile in chain
    }
    return chain, credentials


def harness():
    workspace = uuid4()
    run = NS(id=uuid4(), workspace_id=workspace)
    context = NS(
        workspace_id=str(workspace),
        request_id="test",
        organization=NS(principal=NS(trace_id="test")),
    )
    # Worker fixtures clone this profile with vars(); keep its fields aligned
    # with the frozen gateway snapshot while allowing workspace rebinding.
    profile = NS(
        id=uuid4(),
        workspace_id=workspace,
        provider_credential_id=uuid4(),
        provider="fake",
        model="fake",
        temperature=Decimal("0"),
        timeout_seconds=Decimal("2"),
        provider_egress=ProviderEgress(PROVIDER_EGRESS_POLICY_VERSION, base_url=None),
        capabilities=ModelCapabilities(tool_calling=True, max_context_tokens=16384),
        max_tokens=300,
    )
    plan = ResolvedModelExecutionPlan(primary=profile, retry_policy=RetryPolicy(2))
    runtime = {
        "context_budget": {},
        "max_cost_micro_usd": 200000,
        "research_subagents": {"constraints": ["english"], "exclude": ["news"]},
    }
    state = {
        "runtime": runtime,
        "spec": NS(runtime=runtime, model_plan=plan),
        "tool_definitions": {
            "search_knowledge": replace(
                delegate_research_subtasks_definition(), identity="search_knowledge"
            )
        },
        "usage_records": [],
    }
    adapter = NS(complete=AsyncMock(return_value=RESPONSE))
    gateway = ModelGatewayService(object(), adapter)
    gateway._prepare_frozen_execution = AsyncMock(
        # Keep the initial binding inspectable for fixtures that read return_value.
        return_value=_prepare_fake_execution(context, plan),
        side_effect=_prepare_fake_execution,
    )
    gateway._wait_for_retry = AsyncMock()

    async def reserve(ctx, profile, request, **kw):
        return ModelAttemptBudgetReservation(
            UUID(ctx.workspace_id),
            graph.run.id,
            str(uuid4()),
            kw["attempt_kind"],
            AttemptCostUpperBound(Decimal("0.05"), "USD", "test"),
        )

    budget = NS(
        is_bound_to_run=lambda *a: True,
        reserve_attempt=AsyncMock(side_effect=reserve),
        mark_unknown_outcome=AsyncMock(),
    )
    service = NS(
        model_attempt_budget_factory=lambda *a: budget,
        session_factory=nullcontext,
        model_gateway_factory=lambda _: gateway,
        artifact_recorder=None,
    )
    graph = NS(
        run=run, service=service, context=context, _stop_if_requested=AsyncMock(return_value=None)
    )
    return graph, state, adapter.complete, budget


async def test_harness_binds_credentials_to_replaced_run_workspace():
    graph, state, send, _ = harness()
    original = state["spec"].model_plan.primary
    graph.run = NS(id=uuid4(), workspace_id=uuid4())
    graph.context.workspace_id = str(graph.run.workspace_id)

    result = await execute_research_subagents(graph, state, ARGS)

    assert result.data["subagent_results"][0]["status"] == "SUCCEEDED"
    send.assert_awaited_once()
    profile, credential, _ = send.await_args.args
    assert profile.workspace_id == credential.workspace_id == graph.run.workspace_id
    assert profile.provider_credential_id == credential.id == original.provider_credential_id
    assert credential.base_url is None
    assert original.workspace_id != graph.run.workspace_id


async def test_retry_and_failed_attempt_are_charged():
    graph, state, send, budget = harness()
    send.side_effect = [TimeoutError(), RESPONSE]
    result = await execute_research_subagents(graph, state, ARGS)
    assert send.await_count == budget.reserve_attempt.await_count == 2
    assert [r["attempt_status"] for r in graph.usage_records] == ["FAILED", "SUCCEEDED"]
    assert _aggregate_usage(graph.usage_records)["total_cost_amount"] == Decimal("0.07")
    assert result.data["orchestration_metrics"]["total_cost_micro_usd"] == 70000
    budget.mark_unknown_outcome.assert_awaited_once()


async def test_cancel_retains_inflight_hold():
    graph, state, send, budget = harness()
    started = asyncio.Event()

    async def wait(*args):
        started.set()
        await asyncio.Event().wait()

    send.side_effect = wait
    task = asyncio.create_task(execute_research_subagents(graph, state, ARGS))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert graph.usage_records[0]["attempt_status"] == "CANCELLED"
    assert graph.usage_records[0]["cost"]["amount"] == Decimal("0.05")
    budget.mark_unknown_outcome.assert_awaited_once()


async def test_siblings_see_inflight_parent_hold():
    graph, state, send, _ = harness()
    state["runtime"]["max_cost_micro_usd"] = 60000

    async def yield_once(*args):
        await asyncio.sleep(0.01)
        return RESPONSE

    send.side_effect = yield_once
    result = await execute_research_subagents(
        graph, state, {"subtasks": [TASK, {**TASK, "objective": "Second task"}]}
    )
    assert send.await_count == 1
    assert result.data["orchestration_metrics"]["failed_count"] == 1


@pytest.mark.parametrize(
    "reason", ["support", "budget", "binding", "context", "unpriced", "fanout", "prior"]
)
async def test_no_unprotected_dispatch(reason):
    graph, state, send, budget = harness()
    runtime = state["runtime"]
    if reason == "support":
        runtime["support_answer_policy"] = "support_facts_v1"
    elif reason == "budget":
        runtime["max_cost_micro_usd"] = 49999
    elif reason == "binding":
        budget.is_bound_to_run = lambda *a: False
    elif reason == "context":
        profile = state["spec"].model_plan.primary
        profile.capabilities = replace(profile.capabilities, max_context_tokens=2001)
    elif reason == "unpriced":
        graph.service.model_attempt_budget_factory = None
    elif reason == "fanout":
        runtime["research_subagents"]["parent_budget_micro_usd"] = 500000
    else:
        state["usage_records"].append({"cost": None, "usage": None})
    await execute_research_subagents(
        graph, state, {"subtasks": [TASK, {**TASK, "objective": "Another one"}]}
    )
    send.assert_not_awaited()


@pytest.mark.parametrize("valid", [True, False])
async def test_final_summary_admission_envelope_and_evidence(valid, monkeypatch):
    from packages.agent_runtime.context_budget import ContextBudgetPolicy
    from packages.knowledge.evidence_plan import validate_evidence_view

    graph, state, send, _ = harness()
    admissions = []
    admit = ContextBudgetPolicy.admit

    def track(self, *args, **kwargs):
        admissions.append(kwargs["tool_definitions"])
        return admit(self, *args, **kwargs)

    monkeypatch.setattr(ContextBudgetPolicy, "admit", track)
    state["runtime"]["research_subagents"]["max_steps_per_worker"] = 1
    ref = dict(
        knowledge_base_id="kb", snapshot_id="snapshot", document_revision_id="rev", chunk_id="chunk"
    )
    state["effective_knowledge_snapshots"] = [
        dict(ref, snapshot_id="snapshot" if valid else "other")
    ]
    graph._execute_published_read = AsyncMock(
        return_value=ToolResult.success(
            {"results": [{**ref, "snippet": "Research"}], "evidence_refs": [ref]}
        )
    )
    send.side_effect = [
        replace(
            RESPONSE,
            tool_calls=(
                ModelToolCall(name="search_knowledge", arguments={}, provider_tool_call_id="tool"),
            ),
        ),
        RESPONSE,
    ]
    result = await execute_research_subagents(graph, state, ARGS)
    assert len(admissions) == 2 and admissions[0] and not admissions[1]
    assert _aggregate_usage(graph.usage_records)["total_tokens"] == 22
    envelope = json.loads(send.await_args_list[0].args[2].messages[1].content)
    assert envelope == {
        "objective": "Find results",
        "scope": ["2020"],
        "constraints": ["english"],
        "must_include": ["year"],
        "exclude": ["news"],
    }
    if valid:
        view = result.data["research_evidence"]
        assert validate_evidence_view(view)
        assert state["rag_evidence_registry"][view["results"][0]["id"]]["reference"] == ref
        assert state["rag_evidence_sequence"] == 1
    else:
        assert "research_evidence" not in result.data
        assert "rag_evidence_registry" not in state


async def test_rejected_response_before_fallback_and_unpriced_success():
    graph, state, send, budget = harness()
    plan = state["spec"].model_plan
    fallback = NS(**vars(plan.primary))
    fallback.id = uuid4()
    fallback.provider_credential_id = uuid4()
    fallback.model = "fallback"
    state["spec"].model_plan = replace(plan, fallbacks=(fallback,))
    send.side_effect = [replace(RESPONSE, content=""), replace(RESPONSE, cost_estimate=None)]
    result = await execute_research_subagents(graph, state, ARGS)
    assert budget.reserve_attempt.await_count == 2
    assert [r["attempt_status"] for r in graph.usage_records] == ["FAILED", "SUCCEEDED"]
    assert _aggregate_usage(graph.usage_records)["total_tokens"] == 22
    assert result.data["orchestration_metrics"]["total_cost_micro_usd"] == 70000


async def test_failure_after_paid_step_keeps_both_charges():
    graph, state, send, _ = harness()
    graph._execute_published_read = AsyncMock(return_value=ToolResult.success({}))
    send.side_effect = [
        replace(
            RESPONSE,
            tool_calls=(
                ModelToolCall(name="search_knowledge", arguments={}, provider_tool_call_id="tool"),
            ),
        ),
        RuntimeError(),
    ]
    result = await execute_research_subagents(graph, state, ARGS)
    child = result.data["subagent_results"][0]
    assert child["status"] == "FAILED"
    assert child["cost_micro_usd"] == 70000
    assert child["steps"] == 2
    assert _aggregate_usage(graph.usage_records)["total_cost_amount"] == Decimal("0.07")
