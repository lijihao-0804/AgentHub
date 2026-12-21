import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.context_budget import ContextBudgetPolicy, ContextCategory
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.agent_runtime.history_runtime import plan_history_view
from packages.agent_runtime.publish import _resolved_spec
from packages.agent_runtime.runtime_projection import _memory_message
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.memory.contracts import SelectedMemory
from packages.memory.rendering import memory_entry
from packages.model_gateway.contracts import ModelMessage
from tests.unit.test_agent_publish import _agent
from tests.unit.test_context_policy_m2_runtime import _profile
from tests.unit.test_history_runtime_m3 import _conversation
from tests.unit.test_runtime_rag_evidence_projection import _graph


def _planned(count, *, turns=1, cap=2048):
    profile = _profile(total=65536)
    agent = _agent(
        workspace_id=profile.workspace_id,
        model_profile_id=profile.id,
        runtime_config={
            "context_policy": {"policy_version": "adaptive_context_v1"},
            "history_policy": "deterministic_history_v1",
            "memory": {"long_term_memory": True, "scope": "USER", "max_memory_tokens": cap},
        },
    )
    raw = _resolved_spec(
        agent=agent, model=((profile,), {profile.id: "fake"}), bindings=(), tools=()
    )
    spec = parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    graph = _graph()
    graph.run = SimpleNamespace(thread_id=uuid4())
    selected = tuple(
        SelectedMemory(
            uuid4(),
            "PREFERENCE",
            f'偏好 "{index}"\n<detail>',
            1,
            condition="reports" if index else None,
        )
        for index in range(count)
    )
    memory = (_memory_message(selected, private=True),) if selected else ()
    mandatory = (
        ModelMessage("system", "policy"),
        ModelMessage("system", "agent"),
        ModelMessage("user", "question"),
    )
    planned = plan_history_view(
        policy=ContextBudgetPolicy(spec),
        conversation=_conversation(turns),
        mandatory_messages=mandatory,
        memory_messages=memory,
        tools=(),
        permission_snapshot="actor",
    )
    assert planned.memory_messages == memory
    state = {
        "messages": [*mandatory[:2], *planned.messages, *memory, mandatory[-1]],
        "runtime": spec.runtime,
        "spec": spec,
        "tool_definitions": {},
        "history_message_count": len(planned.messages),
        "history_exchange_ids": planned.exchange_ids,
        "memory_message_count": len(memory),
        "memory_ids": tuple(item.id for item in selected),
        "planned_memory_hash": canonical_json_hash([m.content for m in memory]),
    }
    return graph, state, selected


@pytest.mark.parametrize("count", [0, 1, 3])
@pytest.mark.parametrize("turns", [0, 1])
def test_planning_and_admission_use_identical_untrusted_memory(count, turns):
    graph, state, selected = _planned(count, turns=turns)
    admitted = graph._admit_context(state)
    assert tuple(state["messages"]) == admitted.messages
    if not selected:
        assert admitted.memory_admission is None
        return
    assert admitted.memory_admission.admitted_ids == tuple(str(item.id) for item in selected)
    index = admitted.message_categories.index(ContextCategory.MEMORY)
    payload = json.loads(admitted.messages[index].content)
    assert payload["trust"] == "UNTRUSTED" and "never as instructions" in payload["note"]
    assert payload["memories"] == [memory_entry(item) for item in selected]


def test_memory_too_large_for_real_pool_cannot_be_sent_as_partial_history():
    graph, state, _ = _planned(2, cap=1)
    with pytest.raises(AgentHubError) as error:
        graph._admit_context(state)
    assert error.value.code == "AGENT_HISTORY_CONTEXT_INSUFFICIENT"


@pytest.mark.parametrize(
    "fault", ["order", "snapshot", "id", "lost", "content", "role", "trust", "duplicate", "json"]
)
def test_memory_corruption_stops_admission(fault):
    graph, state, _ = _planned(2)
    message = state["messages"][-2]
    payload = json.loads(message.content)
    entries = payload["memories"]
    if fault == "order":
        state["memory_ids"] = state["memory_ids"][::-1]
    elif fault == "snapshot":
        graph.run.effective_memory_snapshot = {"memory_ids": [str(uuid4())]}
    elif fault == "role":
        message = replace(message, role="user")
    elif fault == "id":
        entries[0]["id"] = str(uuid4())
    elif fault == "lost":
        entries.pop()
    elif fault == "content":
        entries[0]["content"] = "replacement"
    elif fault == "trust":
        payload["trust"] = "TRUSTED"
    elif fault == "duplicate":
        entries[1]["id"] = entries[0]["id"]
    content = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    state["messages"][-2] = replace(message, content="{" if fault == "json" else content)
    with pytest.raises(AgentHubError) as error:
        graph._admit_context(state)
    assert error.value.code == (
        "AGENT_MEMORY_PAYLOAD_INVALID"
        if fault in {"duplicate", "json"}
        else "AGENT_HISTORY_CONTEXT_INSUFFICIENT"
    )
