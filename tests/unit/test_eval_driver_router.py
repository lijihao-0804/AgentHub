"""Driver router must send MULTI_STEP+scenario to the scenario driver."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.evaluation.driver_router import EvaluationDriverRouter


class _RecordingDriver:
    def __init__(self, label: str) -> None:
        self.label = label
        self.calls = 0

    async def prepare(self, *, run, variant, item):
        self.calls += 1
        return self.label


def _router(scenario):
    return EvaluationDriverRouter(
        interactive_driver=_RecordingDriver("INTERACTIVE"),
        runtime_driver=_RecordingDriver("RUNTIME"),
        prefix_driver=_RecordingDriver("PREFIX"),
        scenario_driver=scenario,
        sandbox_workspace_ids={uuid4()},
    )


def _item(category, input_):
    return SimpleNamespace(category=category, input=input_)


@pytest.mark.asyncio
async def test_scenario_multi_step_routes_to_scenario_driver() -> None:
    scenario = _RecordingDriver("SCENARIO")
    router = _router(scenario)
    run = SimpleNamespace(workspace_id=uuid4())
    result = await router.prepare(
        run=run,
        variant=SimpleNamespace(),
        item=_item("MULTI_STEP", {"scenario": {"user_turns": ["hi"]}}),
    )
    assert result == "SCENARIO"
    assert scenario.calls == 1


@pytest.mark.asyncio
async def test_multi_step_without_scenario_uses_runtime() -> None:
    router = _router(_RecordingDriver("SCENARIO"))
    run = SimpleNamespace(workspace_id=uuid4())
    result = await router.prepare(
        run=run, variant=SimpleNamespace(), item=_item("MULTI_STEP", {"steps": []})
    )
    assert result == "RUNTIME"


@pytest.mark.asyncio
async def test_scenario_without_driver_falls_back_to_runtime() -> None:
    router = _router(None)
    run = SimpleNamespace(workspace_id=uuid4())
    result = await router.prepare(
        run=run, variant=SimpleNamespace(), item=_item("MULTI_STEP", {"scenario": {}})
    )
    assert result == "RUNTIME"


@pytest.mark.asyncio
async def test_scenario_routes_fence_and_keeps_each_repetition_evidence(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import AsyncMock

    from packages.evaluation.evidence.service import EvidenceService
    from packages.evaluation.scenario_runner import ScenarioEvaluationDriver

    workspace = uuid4()
    run = SimpleNamespace(
        id=uuid4(), workspace_id=workspace, execution_policy_version_id=uuid4(), lease_generation=4
    )
    item = _item(
        "MULTI_STEP",
        {
            "task": "hello",
            "scenario": {
                "schema_version": 1,
                "fixture_kind": "support_customer",
                "user_turns": ["hello"],
            },
        },
    )
    item.case_key = "same-item"
    item.expected = {
        "scenario": dict(
            schema_version=1,
            ticket_count=0,
            approval_decisions=[],
            required_tools=[],
            forbidden_tools=[],
            reference_answer="private",
            answer_available=True,
        )
    }
    context = SimpleNamespace(
        workspace_id=str(workspace),
        execution_origin="EVALUATION",
        permissions={"evaluation_run"},
    )
    session = AsyncMock()
    session.scalar.return_value = SimpleNamespace(customer_ref="fixture")
    session.scalars.return_value = []
    runtime = SimpleNamespace(session_factory=lambda: nullcontext(session))
    scenarios = SimpleNamespace(runtime=runtime, prepare_first=AsyncMock(), execute=AsyncMock())
    router = _router(
        ScenarioEvaluationDriver(
            scenarios, AsyncMock(return_value=context), AsyncMock(return_value=uuid4())
        )
    )
    facts = AsyncMock()
    monkeypatch.setattr(EvidenceService, "record_fact", facts)
    ids = [uuid4(), uuid4()]
    variant = SimpleNamespace(agent_version_id=uuid4(), effective_knowledge_snapshots=[])
    for case_id in ids:
        agent_id = uuid4()
        scenarios.prepare_first.return_value = SimpleNamespace(
            case_result_id=case_id, run_id=agent_id, instance_id="episode", thread_id=uuid4()
        )
        scenarios.execute.return_value = dict(
            turns=[
                dict(
                    run_id=str(agent_id),
                    status="SUCCEEDED",
                    cost_amount=None,
                    cost_currency=None,
                    input_tokens=2,
                    output_tokens=1,
                )
            ],
            execution_complete=True,
            unused_approval_decision_count=0,
            latency_ms=5,
        )
        prepared = await router.prepare(
            run=run, variant=variant, item=item, case_identity=SimpleNamespace(case_id=case_id)
        )
        assert scenarios.prepare_first.await_args.kwargs["case_result_id"] == case_id
        assert scenarios.prepare_first.await_args.kwargs["lease_fence"] == 4
        result = await prepared.execute()
        assert result.total_tokens == 3 and result.cost_amount is None
    assert [call.kwargs["case_result_id"] for call in facts.await_args_list] == ids
    assert len({call.kwargs["dedup_key"] for call in facts.await_args_list}) == 2
