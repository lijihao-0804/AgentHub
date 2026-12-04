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
