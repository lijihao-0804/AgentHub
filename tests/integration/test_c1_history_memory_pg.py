"""Frozen thread history with real private memory selection and a recording gateway."""

import json
from dataclasses import replace
from uuid import UUID

import pytest

from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.agent_runtime.publish import _resolved_spec
from packages.core.canonical.json_hash import canonical_json_hash
from packages.memory.contracts import MemoryCandidate
from packages.memory.store import SqlAlchemyMemoryStore
from tests.integration import test_history_runtime_m3 as history
from tests.unit.test_agent_publish import _agent
from tests.unit.test_context_policy_m2_runtime import _profile

factory = history.factory
pytestmark = history.pytestmark


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "cap"), [(0, 2048), (1, 2048), (2, 2048), (2, 1)])
async def test_thread_and_private_memory_reach_gateway_intact(factory, count, cap):
    base = await history._seed_workspace(factory)
    thread = await history._create_thread(factory, base)
    await history._add_exchange(factory, base, thread_id=thread, sequence=1)
    _, run_id = await history._add_exchange(
        factory, base, thread_id=thread, sequence=2, status="RUNNING"
    )
    async with factory() as session:
        version = await session.get(AgentVersion, base["version_id"])
        model = version.resolved_spec["model"]
        profile = replace(
            _profile(total=32768, workspace=base["workspace_id"]),
            id=UUID(model["profile_id"]),
            provider_credential_id=UUID(model["credential_ref"]),
        )
        agent = _agent(
            id=base["agent_id"],
            workspace_id=base["workspace_id"],
            model_profile_id=profile.id,
            runtime_config={
                "context_policy": {"policy_version": "adaptive_context_v1"},
                "history_policy": "deterministic_history_v1",
                "memory": {"long_term_memory": True, "scope": "USER", "max_memory_tokens": cap},
            },
        )
        spec = _resolved_spec(
            agent=agent, model=((profile,), {profile.id: "fake"}), bindings=(), tools=()
        )
        version.spec_schema_version = spec["spec_schema_version"]
        version.resolved_spec = spec
        version.resolved_spec_hash = canonical_json_hash(spec)
        await session.commit()
        run = await session.get(AgentRun, run_id)

    store = SqlAlchemyMemoryStore(factory)
    notes = ("I prefer brief question summaries.", "I prefer examples in Chinese.")[:count]
    if notes:
        ids = await store.record(
            workspace_id=base["workspace_id"],
            agent_id=base["agent_id"],
            owner_user_id=base["user_id"],
            thread_id=None,
            source_run_id=None,
            candidates=tuple(MemoryCandidate(content=text, kind="PREFERENCE") for text in notes),
        )
        assert len(ids) == count
    requests = []
    graph = history._blocked_summary_graph(factory, base, run, requests=requests)
    graph.service.memory_selector = store
    state = await graph.prepare({})
    assert state["history_message_count"] == 2
    assert len(state["memory_ids"]) == count
    async with factory() as session:
        saved = await session.get(AgentRun, run_id)
        frozen = saved.effective_memory_snapshot["memory_ids"]
        assert frozen == [str(value) for value in state["memory_ids"]]
        assert saved.effective_thread_history_snapshot["plan"]["planned_tokens"] > 0
    planned = tuple(state["messages"])
    result = await graph.model(state)
    if cap == 1:
        assert result["failure_code"] == "AGENT_HISTORY_CONTEXT_INSUFFICIENT"
        assert not requests
        return
    assert len(requests) == 1
    messages = tuple(requests[0].messages)
    assert messages == planned
    assert [m.content for m in messages if m.role == "user"] == ["question 1", "question 2"]
    if notes:
        payload = json.loads(messages[-2].content)
        assert payload["trust"] == "UNTRUSTED"
        assert [entry["id"] for entry in payload["memories"]] == frozen
        assert {entry["content"] for entry in payload["memories"]} == set(notes)
