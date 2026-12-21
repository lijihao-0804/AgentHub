"""Offline checks at the producer, context budget and checkpoint boundaries."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.runtime_graph_inference import _persistent_messages, _retain_admission
from packages.agent_runtime.turn_material import (
    TurnMaterial,
    bind_turn_material,
    current_turn_material,
)
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage
from tests.unit.test_ce02_context_overflow import _fixture


def _turn(material):
    fixture = _fixture(mode="stream")
    fixture.graph.run = SimpleNamespace(id=material.run_id, thread_id=uuid4())
    fixture.state["messages"] = fixture.state["messages"][:3]
    return fixture.graph, fixture.state


def _invalid(error, material):
    assert (error.value.code, error.value.status_code) == ("TURN_MATERIAL_INVALID", 409)
    assert material.text not in str(error.value)


@pytest.mark.asyncio
async def test_two_producers_inherit_only_their_own_binding_after_parent_reset():
    first, second = (TurnMaterial(uuid4(), f"private-{uuid4()}") for _ in range(2))
    rendezvous = asyncio.Barrier(2)

    async def producer(own, other):
        graph, state = _turn(own)
        await rendezvous.wait()
        assert current_turn_material() is own
        admitted = graph._admit_context(state)
        assert admitted.messages[-1].content.count(own.text) == 1
        assert other.text not in repr(admitted.messages)
        with bind_turn_material(other):
            with pytest.raises(AgentHubError) as error:
                graph._admit_context(state)
            _invalid(error, other)
            with pytest.raises(AgentHubError) as error:
                _persistent_messages(state, admitted)
            _invalid(error, own)
        await rendezvous.wait()
        assert current_turn_material() is own
        assert _persistent_messages(state, admitted) == state["messages"]

    assert current_turn_material() is None
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        for own, other in ((first, second), (second, first)):
            with bind_turn_material(own):
                group.create_task(producer(own, other))
            assert current_turn_material() is None
    assert current_turn_material() is None
    graph, state = _turn(first)
    assert list(graph._admit_context(state).messages) == state["messages"]


@pytest.mark.asyncio
async def test_cancelled_task_unwinds_nested_bindings():
    ready = asyncio.Event()
    outer, inner = TurnMaterial(uuid4(), "outer"), TurnMaterial(uuid4(), "inner")
    observed = []

    async def blocked():
        try:
            with bind_turn_material(outer):
                try:
                    with bind_turn_material(inner):
                        ready.set()
                        await asyncio.Event().wait()
                finally:
                    observed.append(current_turn_material())
        finally:
            observed.append(current_turn_material())

    task = asyncio.create_task(blocked())
    await ready.wait()
    assert current_turn_material() is None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observed == [outer, None]


def test_long_material_is_mandatory_and_never_partially_retained():
    text = json.dumps(
        {
            "practice_snapshot": "x" * 7996 + "尾部标记",
            "progress": {"problem_id": 146, "rounds": 2, "submits": 3, "ac_submits": 1},
        },
        ensure_ascii=False,
    )
    material = TurnMaterial(uuid4(), text)
    graph, state = _turn(material)
    original = list(state["messages"])
    plain = graph._admit_context(state)
    with pytest.raises(AgentHubError) as error, bind_turn_material(material):
        admitted = graph._admit_context(state)
        cost = admitted.usage.estimated_input_after
        assert cost > plain.usage.estimated_input_after
        exact = graph._admit_context(state, input_cap_tokens=cost)
        assert exact.messages[-1].content.count(text) == 1
        assert _persistent_messages(state, exact) == original
        assert graph._emergency_admission(state, exact) is None
        graph._admit_context(state, input_cap_tokens=cost - 1)
    assert error.value.code == "AGENT_CONTEXT_BUDGET_EXCEEDED"
    assert "尾部标记" not in str(error.value)
    assert current_turn_material() is None
    assert state["messages"] == original


def test_emergency_readmission_drops_history_and_charges_material_once():
    material = TurnMaterial(uuid4(), "private-facts-146")
    graph, state = _turn(material)
    recent = [ModelMessage("user", "recent"), ModelMessage("assistant", "reply")]
    state["messages"][2:2] = recent
    original = list(state["messages"])
    state["messages"][2:2] = [ModelMessage("user", "old"), ModelMessage("assistant", "a" * 5000)]
    state["history_message_count"] = 4
    with bind_turn_material(material):
        initial = graph._admit_context(state)
        assert len(initial.messages) == 7
        _retain_admission(state, initial)
        assert material.text not in repr(state["messages"])
        retry = graph._emergency_admission(state, initial)
        assert retry is not None and len(retry.messages) == 5
        assert retry.usage.dropped_exchange_count == 1
        assert retry.messages[-1] == initial.messages[-1]
        assert retry.messages[-1].content.count(material.text) == 1
        assert _persistent_messages(state, retry) == original
        _retain_admission(state, retry)
        assert state["history_message_count"] == 2
        assert state["messages"] == original
        again = graph._admit_context(state)
        assert again.messages == retry.messages
        assert again.usage.estimated_input_after == retry.usage.estimated_input_after


@pytest.mark.parametrize("fault", ["truncated", "duplicated", "missing", "altered"])
def test_corrupt_admission_cannot_update_checkpoint(fault):
    material = TurnMaterial(uuid4(), "private-progress")
    graph, state = _turn(material)
    original = list(state["messages"])
    with bind_turn_material(material):
        admission = graph._admit_context(state)
        *prefix, last = admission.messages
        damaged = {
            "truncated": [*prefix, replace(last, content=last.content[:-1])],
            "duplicated": [*prefix, last, last],
            "missing": original,
            "altered": [*prefix, replace(last, content=last.content.replace(material.text, "X"))],
        }[fault]
        categories = admission.message_categories
        if fault == "duplicated":
            categories = (*categories, categories[-1])
        corrupted = replace(admission, messages=tuple(damaged), message_categories=categories)
        with pytest.raises(AgentHubError) as error:
            _retain_admission(state, corrupted)
        _invalid(error, material)
        assert state["messages"] == original
        with pytest.raises(AgentHubError) as error:
            graph._admit_context({**state, "messages": list(admission.messages)})
        _invalid(error, material)
        with pytest.raises(AgentHubError) as error:
            graph._admit_context({**state, "working_state": {"revision": 1}})
        _invalid(error, material)
