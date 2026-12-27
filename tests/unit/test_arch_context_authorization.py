"""Authorization belongs to one Run and must survive projection and resume."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest

from packages.agent_runtime.context.history_authorization import (
    require_owned_sources,
    verify_frozen_messages,
    verify_memory_message,
)
from packages.agent_runtime.context.history_runtime import thread_turn_messages
from packages.agent_runtime.context_budget import ContextBudgetPolicy
from packages.agent_runtime.memory_tools import (
    THREAD_HISTORY_SEARCH,
    thread_history_search_definition,
)
from packages.agent_runtime.runtime_projection import _memory_message
from packages.agent_runtime.tool_offload import READ_ARTIFACT, read_tool_artifact_definition
from packages.agent_runtime.work_layer import ThreadConversation, ThreadTurnContext
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.adapters.litellm.adapter import openai_compatible_model_input
from packages.model_gateway.contracts import ModelMessage, ModelRequest, ModelToolCall
from tests.unit.test_agent_publish import _agent, _spec
from tests.unit.test_history_runtime_m3 import _conversation
from tests.unit.test_memory_delivery_attribution import _admit, _memories
from tests.unit.test_runtime_rag_evidence_projection import _frozen_spec, _model_graph


def _case():
    requests = []
    graph = _model_graph(request_sink=requests)
    run = graph.run
    run.workspace_id, run.thread_id, run.thread_turn_id, run.created_by = (
        uuid4() for _ in range(4)
    )
    graph.context = SimpleNamespace(
        user_id=str(run.created_by),
        workspace_id=str(run.workspace_id),
        execution_origin="API",
        permissions={"agent_run", "workspace_read", "tool_run"},
    )
    graph.service._authoritative_run_context = AsyncMock(return_value=graph.context)
    prior = ThreadTurnContext("old question", "old answer", run_id=uuid4())
    provider = SimpleNamespace(
        conversation=AsyncMock(return_value=ThreadConversation(turns=(prior,), turns_available=1)),
        model_evidence_sources=AsyncMock(return_value={prior.run_id: None}),
        search=AsyncMock(
            return_value=(
                SimpleNamespace(
                    run_id=prior.run_id,
                    user_input=prior.user_input,
                    final_output=prior.final_output,
                    sequence=1,
                    matched_terms=("old",),
                ),
            )
        ),
    )
    graph.service.thread_context_provider = provider
    graph.service.thread_context_max_turns = 4
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.return_value = [
        (run.id, 2, "question", None),
        (prior.run_id, 1, prior.user_input, prior.final_output),
    ]
    graph.service.session_factory = lambda: session
    state = {
        "run_id": str(run.id),
        "agent_version_id": str(run.agent_version_id),
        "spec": _frozen_spec(20_000),
        "runtime": {
            "max_steps": 5,
            "context_budget": graph._runtime_context_budget,
            "memory": {"thread_history_search": True},
        },
        "messages": [
            ModelMessage("system", "policy"),
            ModelMessage("system", "agent"),
            ModelMessage("user", "question"),
        ],
        "tool_definitions": {THREAD_HISTORY_SEARCH: thread_history_search_definition()},
    }
    return graph, state, prior, provider, session, requests


@pytest.mark.asyncio
async def test_owner_check_preserves_run_to_position_mapping_for_indirect_history():
    graph, _, prior, _, session, _ = _case()
    session.execute.return_value = [(graph.run.id, 2), (prior.run_id, 1)]
    assert await require_owned_sources(
        graph.service.session_factory, graph.run, [prior.run_id]
    ) == {prior.run_id: 1}


@pytest.mark.asyncio
async def test_prepared_evaluation_cannot_dispatch_model_with_online_context():
    graph, state, _, _, _, requests = _case()
    graph.run.is_evaluation = True
    graph.run.thread_id = None
    graph.context.execution_origin = "API"
    state["tool_definitions"] = {}
    result = await graph.model(state)
    assert result["failure_code"] == "EVALUATION_BINDING_MISSING"
    assert not requests


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["API", "missing", "revoked", "EVALUATION"])
async def test_evaluation_without_history_refreshes_before_dispatch(origin):
    graph, state, _, _, _, requests = _case()
    graph.run.thread_id = None
    state["tool_definitions"] = {}
    graph.context.execution_origin = "EVALUATION"
    graph.service.run_governance = SimpleNamespace(
        model_dispatch_scope=AsyncMock(return_value="a" * 64)
    )
    if origin == "missing":
        graph.service._authoritative_run_context = None
    elif origin == "revoked":
        graph.service._authoritative_run_context.side_effect = AgentHubError(
            "EVALUATION_BINDING_MISSING", "Evaluation binding missing.", 409
        )
    else:
        graph.service._authoritative_run_context.return_value = SimpleNamespace(
            **{**vars(graph.context), "execution_origin": origin}
        )
    result = await graph.model(state)
    if origin == "EVALUATION":
        # The history binding and the immediate dispatch guard independently
        # refresh the same actor and Run, even with no prior messages.
        assert graph.service._authoritative_run_context.await_args_list == [
            call(graph.context, graph.run),
            call(graph.context, graph.run),
        ]
        assert len(requests) == 1
    else:
        assert not requests
        assert result["failure_code"] == "EVALUATION_BINDING_MISSING"


def _exchange(state, name, arguments, data):
    state["messages"].extend(
        [
            ModelMessage("assistant", tool_calls=(ModelToolCall(name, arguments, "x"),)),
            ModelMessage(
                "tool",
                json.dumps({"status": "SUCCESS", "trust": "UNTRUSTED", "data": data}),
                name=name,
                tool_call_id="x",
            ),
        ]
    )


@pytest.mark.asyncio
async def test_unbound_historical_slice_cannot_reach_gateway():
    graph, state, _, provider, _, requests = _case()
    state["runtime"]["tool_output_offload"] = {"enabled": True}
    state["tool_definitions"][READ_ARTIFACT] = read_tool_artifact_definition(identity=READ_ARTIFACT)
    args = {"artifact_ref": "history-1-art-" + "a" * 32}
    _exchange(state, READ_ARTIFACT, args, {**args, "content": "old slice"})
    provider.model_evidence_sources.return_value = {}
    result = await graph.model(state)
    assert not requests
    assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact", [False, True])
async def test_read_checkpoint_binds_visible_result_and_original_source(artifact):
    graph, state, prior, provider, session, _ = _case()
    graph.service.artifact_recorder = None
    graph.service.tool_artifact_store = AsyncMock()
    name, arguments = THREAD_HISTORY_SEARCH, {"query": "old"}
    if artifact:
        name = READ_ARTIFACT
        arguments = {"artifact_ref": "history-1-art-" + "a" * 32}
        state["tool_definitions"][name] = read_tool_artifact_definition(identity=name)
        state["runtime"]["tool_output_offload"] = {"enabled": True}

        async def read_slice(state, args, *, source_ids, budget):
            source_ids.append(prior.run_id)
            return {**args, "content": "owned slice"}

        graph._read_scoped_artifact = read_slice
    else:
        provider.search.return_value[0].final_output = "文" * 799 + "…"
        session.execute.return_value[1] = (prior.run_id, 1, " old question ", "文" * 850)
        state["runtime"]["context_budget"]["max_tool_result_tokens"] = 200
    call = {"name": name, "tool_call_id": "x", "arguments": arguments}
    state.update(pending_tool_calls=[call], proposed_tool_calls=[call])
    state["messages"].append(
        ModelMessage("assistant", tool_calls=(ModelToolCall(name, arguments, "x"),))
    )
    state.update(await graph.read_execute(state))
    state.update(await graph.observation(state))
    assert state["history_search_run_ids"] == [prior.run_id]
    message = state["messages"][-1]
    payload = json.loads(message.content)
    assert payload["status"] == "SUCCESS"
    await graph._recheck_model_context(state)
    if not artifact:
        assert payload["truncated"] is True
        session.execute.return_value[1] = (prior.run_id, 1, "old question", "changed")
        with pytest.raises(AgentHubError, match="source binding"):
            await graph._recheck_model_context(state)
        session.execute.return_value[1] = (prior.run_id, 1, "old question", "文" * 850)
    payload["data"]["content" if artifact else "preview"] = "substituted"
    state["messages"][-1] = replace(message, content=json.dumps(payload))
    with pytest.raises(AgentHubError, match="source binding"):
        await graph._recheck_model_context(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["user_input", "final_output"])
async def test_same_position_cannot_authorize_replaced_search_text(field):
    graph, state, prior, provider, _, requests = _case()
    state["history_search_run_ids"] = [prior.run_id]
    hit = {
        "sequence": 1,
        "user_input": prior.user_input,
        "final_output": prior.final_output,
        "matched_terms": ["old"],
    }
    hit[field] = "substituted"
    _exchange(
        state,
        THREAD_HISTORY_SEARCH,
        {"query": "old"},
        {"query": "old", "match_count": 1, "turns": [hit]},
    )
    result = await graph.model(state)
    assert not requests
    assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
    provider.search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["legacy", "search", "frozen"])
async def test_wrong_actor_stops_before_loading_history(path):
    graph, state, _, provider, _, _ = _case()
    graph.context.user_id = str(uuid4())
    ws = graph.run.workspace_id
    if path == "search":
        result = await graph._search_thread_history({"query": "old"}, workspace_id=ws, state=state)
        assert result.error_code == "FORBIDDEN"
    else:
        with pytest.raises(AgentHubError) as error:
            await (
                graph._thread_history(ws) if path == "legacy" else graph._frozen_thread_history(ws)
            )
        assert error.value.code == "FORBIDDEN"
    provider.search.assert_not_awaited()
    provider.conversation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["missing_owner", "future", "permission_lost", "revoked", "changed", "none"]
)
async def test_legacy_gateway_requires_live_ordered_owned_pairs(fault):
    graph, state, prior, provider, session, requests = _case()
    ids = []
    messages, _ = await graph._thread_history(graph.run.workspace_id, source_ids=ids)
    state["messages"][2:2] = messages
    state.update(history_message_count=2, legacy_history_run_ids=ids)
    if fault == "missing_owner":
        session.execute.return_value = [(graph.run.id, 2)]
    elif fault == "future":
        session.execute.return_value = [(graph.run.id, 2), (prior.run_id, 3)]
    elif fault == "permission_lost":
        graph.service._authoritative_run_context.return_value = SimpleNamespace(
            user_id=graph.context.user_id,
            workspace_id=graph.context.workspace_id,
            execution_origin=graph.context.execution_origin,
            permissions=graph.context.permissions - {"agent_run"},
        )
    elif fault == "revoked":
        provider.model_evidence_sources.return_value = {}
    elif fault == "changed":
        state["messages"][3] = ModelMessage("assistant", "forged")
    result = await graph.model(state)
    if fault in {"missing_owner", "future", "permission_lost"}:
        assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
        assert result["run_status"] == "NEEDS_ATTENTION"
        assert not requests
        return
    if fault in {"revoked", "changed"}:
        assert result["failure_code"] == "AGENT_HISTORY_SNAPSHOT_INVALID"
        assert not requests
        return
    assert requests[0].messages[2:4] == tuple(messages)
    sql = str(session.execute.await_args.args[0])
    assert "agent_threads.created_by =" in sql and "agent_runs.created_by =" in sql
    assert "agent_versions.agent_id = agent_threads.agent_id" in sql
    assert "thread_turns.agent_run_id = agent_runs.id" in sql
    assert "agent_runs.workspace_id =" in sql


@pytest.mark.asyncio
async def test_search_grant_is_not_cached_or_exposed_to_the_model():
    graph, state, prior, provider, _, requests = _case()
    ids = []
    result = await graph._search_thread_history(
        {"query": "old"}, workspace_id=graph.run.workspace_id, state=state, source_ids=ids
    )
    assert ids == [prior.run_id] and str(prior.run_id) not in json.dumps(result.data)
    state["history_search_run_ids"] = ids
    state["messages"].extend(
        [
            ModelMessage(
                "assistant",
                tool_calls=(ModelToolCall(THREAD_HISTORY_SEARCH, {"query": "old"}, "x"),),
            ),
            ModelMessage(
                "tool",
                json.dumps({"status": "SUCCESS", "data": result.data}),
                name=THREAD_HISTORY_SEARCH,
                tool_call_id="x",
            ),
        ]
    )
    await graph._recheck_model_context(state)
    provider.model_evidence_sources.return_value = {}
    rejected = await graph.model(state)
    assert rejected["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
    assert rejected["run_status"] == "NEEDS_ATTENTION"
    assert not requests
    provider.search.assert_awaited_once()
    other, other_state, _, _, _, _ = _case()
    await other._recheck_model_context(other_state)
    assert "history_search_run_ids" not in other_state
    with pytest.raises(AgentHubError, match="another run"):
        await other._recheck_model_context(state)


@pytest.mark.asyncio
async def test_search_cannot_borrow_another_position_from_same_thread():
    graph, state, prior, _, _, _ = _case()
    state["history_search_run_ids"] = [prior.run_id]
    state["messages"].append(
        ModelMessage(
            "tool",
            json.dumps(
                {"status": "SUCCESS", "data": {"match_count": 1, "turns": [{"sequence": 42}]}}
            ),
            name=THREAD_HISTORY_SEARCH,
            tool_call_id="x",
        )
    )
    with pytest.raises(AgentHubError, match="source binding"):
        await graph._recheck_model_context(state)


@pytest.mark.asyncio
async def test_guessed_historical_artifact_rechecks_evidence_before_checkpoint_read():
    graph, state, _, provider, _, _ = _case()
    provider.model_evidence_sources.return_value = {}
    graph._history_manifests = AsyncMock()
    graph._is_artifact_reader = lambda *_: True
    state["runtime"]["tool_output_offload"] = {"enabled": True}
    await graph._read_scoped_artifact(
        state, {"artifact_ref": "history-1-art-" + "a" * 32}, budget=256
    )
    provider.model_evidence_sources.assert_awaited_once()
    graph._history_manifests.assert_not_awaited()


@pytest.mark.asyncio
async def test_unbound_search_checkpoint_cannot_replay_a_hit_or_rerun_search():
    graph, state, _, provider, _, _ = _case()
    message = ModelMessage(
        "tool",
        json.dumps({"status": "SUCCESS", "data": {"turns": [{"sequence": 1}]}}),
        name=THREAD_HISTORY_SEARCH,
        tool_call_id="old",
    )
    state["messages"].append(message)
    with pytest.raises(AgentHubError, match="source binding"):
        await graph._recheck_model_context(state)
    provider.search.assert_not_awaited()
    state["messages"][-1] = replace(
        message, content=json.dumps({"status": "SUCCESS", "data": {"turns": [], "match_count": 0}})
    )
    await graph._recheck_model_context(state)


@pytest.mark.asyncio
async def test_private_memory_reloads_frozen_ids_under_original_agent_and_creator():
    graph, state, _, _, session, _ = _case()
    agent = _agent(
        workspace_id=graph.run.workspace_id,
        runtime_config={"memory": {"scope": "USER", "long_term_memory": True}},
    )
    raw = _spec(agent)
    graph.run.resolved_spec_hash = canonical_json_hash(raw)
    session.scalar.return_value = SimpleNamespace(
        agent_id=agent.id, resolved_spec=raw, resolved_spec_hash=graph.run.resolved_spec_hash
    )
    selected = _memories()
    graph.run.effective_memory_snapshot = {
        "selected_at": "2026-01-01T00:00:00Z",
        "memory_ids": [str(m.id) for m in selected],
    }
    selector = AsyncMock()
    selector.load.return_value = selected
    graph.service.memory_selector = selector
    state["messages"].insert(2, _memory_message(selected, private=True))
    state.update(memory_message_count=1, memory_ids=tuple(m.id for m in selected))
    await graph._recheck_model_context(state)
    selector.load.assert_awaited_once_with(
        workspace_id=graph.run.workspace_id,
        agent_id=agent.id,
        owner_user_id=graph.run.created_by,
        memory_ids=state["memory_ids"],
        include_shared_constraints=True,
        memory_content_hashes=None,
    )
    selector.load.return_value = ()
    with pytest.raises(AgentHubError, match="no longer available"):
        await graph._recheck_model_context(state)
    selector.select.assert_not_awaited()


def test_frozen_projection_binds_wire_arguments_and_source_positions():
    history = _conversation(1)
    original = history.turns[0]
    call = ModelToolCall("lookup", {"中文": ['引号"'], "flag": True}, "same")
    turn = replace(
        original,
        messages=(
            original.messages[0],
            ModelMessage("assistant", tool_calls=(call,)),
            ModelMessage("tool", "ok", name="lookup", tool_call_id="same"),
            original.messages[1],
        ),
    )
    history = replace(history, turns=(turn,))
    messages = thread_turn_messages(turn)
    key = history.source_manifest.selected_sources[0].source_id
    state = dict(
        messages=[None, None, *messages], history_message_count=4, history_exchange_ids=[key] * 4
    )
    verify_frozen_messages(state, history)
    seen = []
    policy = ContextBudgetPolicy(_frozen_spec(20_000))
    policy._estimate_text = lambda text: seen.append(text) or len(text)
    policy._estimate_message(messages[1])
    wire = openai_compatible_model_input(ModelRequest(messages=messages))
    encoded = wire["messages"][1]["tool_calls"][0]["function"]["arguments"]
    assert encoded in seen and encoded == call.arguments_json()
    state["history_exchange_ids"][0] = "another-turn"
    with pytest.raises(AgentHubError):
        verify_frozen_messages(state, history)
    state["history_exchange_ids"][0] = key
    messages[1].tool_calls[0].arguments["flag"] = 1
    assert call.arguments["flag"] is True
    with pytest.raises(AgentHubError):
        verify_frozen_messages(state, history)


def test_memory_budget_can_drop_entries_but_cannot_replace_content():
    selected = _memories()
    frozen = _memory_message(selected)
    admitted = _admit(selected).messages[1]
    verify_memory_message(admitted, frozen)
    payload = json.loads(admitted.content)
    payload["memories"][0]["content"] = "foreign note"
    with pytest.raises(AgentHubError):
        verify_memory_message(replace(admitted, content=json.dumps(payload)), frozen)
