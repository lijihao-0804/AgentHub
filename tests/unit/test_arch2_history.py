"""Offline replay checks from graph execution to the model boundary."""

import json
from dataclasses import replace
from uuid import UUID, uuid4

import pytest

from packages.agent_runtime.history_transcript import build_turn_transcript
from packages.agent_runtime.memory_tools import THREAD_HISTORY_SEARCH
from packages.agent_runtime.work_layer import ThreadConversation
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage, ModelToolCall
from tests.unit.test_arch_context_authorization import _case, _exchange


@pytest.mark.asyncio
async def test_unnamed_persisted_search_cannot_skip_original_source_authorization():
    graph, state, prior, _, _, _ = _case()
    hit = {"sequence": 1, "user_input": "old", "final_output": "restricted"}
    _exchange(state, THREAD_HISTORY_SEARCH, {"query": "old"}, {"match_count": 1, "turns": [hit]})
    transcript = build_turn_transcript(
        run_id=prior.run_id,
        turn_id=uuid4(),
        messages=[
            ModelMessage("user", prior.user_input),
            state["messages"][-2],
            replace(state["messages"][-1], name=None),
            ModelMessage("assistant", prior.final_output),
        ],
    )
    turn = replace(prior, sequence=2, messages=transcript.model_messages)
    with pytest.raises(AgentHubError, match="Historical search"):
        await graph._history_evidence_registry(
            ThreadConversation(turns=(turn,)), workspace_id=graph.run.workspace_id
        )


@pytest.mark.asyncio
async def test_live_search_result_cannot_disguise_itself_as_another_tool():
    graph, state, _, _, _, requests = _case()
    _exchange(state, THREAD_HISTORY_SEARCH, {"query": "old"}, {"turns": [{"sequence": 1}]})
    state["messages"][-1] = replace(state["messages"][-1], name="other")
    result = await graph.model(state)
    assert not requests
    assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"


@pytest.mark.asyncio
async def test_compressed_search_can_resume_without_repeating_lookup():
    graph, state, prior, provider, session, requests = _case()
    graph.context.execution_origin = "API"
    graph.service.artifact_recorder = None
    graph.service.tool_artifact_store = None
    provider.search.return_value[0].final_output = "文" * 799 + "…"
    session.execute.return_value[1] = (prior.run_id, 1, "old question", "文" * 850)
    state["runtime"]["context_budget"]["max_tool_result_tokens"] = 200
    call = {"name": THREAD_HISTORY_SEARCH, "tool_call_id": "x", "arguments": {"query": "old"}}
    state.update(pending_tool_calls=[call], proposed_tool_calls=[call])
    state["messages"].append(
        ModelMessage("assistant", tool_calls=(ModelToolCall(call["name"], call["arguments"], "x"),))
    )
    state.update(await graph.read_execute(state))
    state.update(await graph.observation(state))
    state.update(await graph.model(state))
    assert len(requests) == 1
    visible = requests[0].messages[-1]
    payload = json.loads(visible.content)
    assert payload["truncated"]
    assert payload["preview"]
    await graph._recheck_model_context(state)
    provider.search.assert_awaited_once()
    payload["preview"] = "substituted"
    state["messages"][state["messages"].index(visible)] = replace(
        visible, content=json.dumps(payload)
    )
    with pytest.raises(AgentHubError, match="source binding"):
        await graph._recheck_model_context(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", "history"])
async def test_stale_zero_counts_cannot_promote_replayed_content_to_mandatory(kind):
    graph, state, prior, _, _, requests = _case()
    if kind == "memory":
        from packages.agent_runtime.runtime_projection import _memory_message
        from tests.unit.test_memory_delivery_attribution import _memories

        state["messages"].insert(2, _memory_message(_memories()))
    else:
        state["messages"][2:2] = [
            ModelMessage("user", prior.user_input),
            ModelMessage("assistant", prior.final_output),
        ]
    state.update(memory_message_count=0, history_message_count=0)
    result = await graph.model(state)
    assert not requests
    assert result["failure_code"] == "AGENT_HISTORY_SNAPSHOT_INVALID"


@pytest.mark.asyncio
async def test_old_search_error_cannot_replay_an_unverified_preview():
    graph, state, prior, _, _, _ = _case()
    _exchange(state, THREAD_HISTORY_SEARCH, {"query": "old"}, {})
    result = replace(
        state["messages"][-1],
        content=json.dumps({"status": "ERROR", "preview": "restricted"}),
    )
    turn = replace(prior, sequence=2, messages=(state["messages"][-2], result))
    with pytest.raises(AgentHubError, match="Historical search"):
        await graph._history_evidence_registry(
            ThreadConversation(turns=(turn,)), workspace_id=graph.run.workspace_id
        )


@pytest.mark.asyncio
async def test_bounded_zero_hits_do_not_require_a_nonexistent_source():
    graph, state, _, provider, _, requests = _case()
    graph.context.execution_origin = "API"
    graph.service.artifact_recorder = None
    graph.service.tool_artifact_store = None
    provider.search.return_value = ()
    state["runtime"]["context_budget"]["max_tool_result_tokens"] = 120
    args = {"query": "空" * 180}
    call = {"name": THREAD_HISTORY_SEARCH, "tool_call_id": "x", "arguments": args}
    state.update(pending_tool_calls=[call], proposed_tool_calls=[call])
    state["messages"].append(
        ModelMessage("assistant", tool_calls=(ModelToolCall(THREAD_HISTORY_SEARCH, args, "x"),))
    )
    state.update(await graph.read_execute(state))
    state.update(await graph.observation(state))
    state.update(await graph.model(state))
    assert len(requests) == 1
    assert not state.get("history_search_run_ids")
    await graph._recheck_model_context(state)
    provider.search.assert_awaited_once()


@pytest.mark.asyncio
async def test_legacy_reader_alias_cannot_make_a_history_slice_plain():
    from packages.agent_runtime.tool_offload import READ_TOOL_ARTIFACT
    from packages.threads.context import SqlAlchemyThreadContextProvider
    from tests.unit.test_review_history_rag_projection import _stored

    graph, _, _, _, session, _ = _case()
    turn, run = _stored({"status": "SUCCESS", "data": {"content": "restricted"}}, {}, {})
    messages = run.thread_history_transcript["messages"]
    call = messages[1]["tool_calls"][0]
    call["name"] = messages[2]["name"] = READ_TOOL_ARTIFACT
    call["arguments"] = {"artifact_ref": "history-1-art-" + "a" * 32}
    session.execute.return_value = [(turn, run)]
    graph.service.thread_context_provider = SqlAlchemyThreadContextProvider(
        graph.service.session_factory
    )
    assert not await graph._authorized_source_ids([run.id], workspace_id=graph.run.workspace_id)


@pytest.mark.asyncio
async def test_linked_search_cannot_smuggle_content_in_artifact_metadata():
    from unittest.mock import AsyncMock

    graph, state, prior, provider, _, _ = _case()
    provider.linked_history_sources = AsyncMock(return_value={1: (prior.run_id, None)})
    hit = {"sequence": 1, "user_input": prior.user_input, "final_output": prior.final_output}
    args = {"query": "old", "include_tool_results": True}
    for forged in (False, True):
        hit["tool_results"] = [{"content": "restricted"}] if forged else []
        _exchange(state, THREAD_HISTORY_SEARCH, args, {"match_count": 1, "turns": [hit]})
        turn = replace(prior, run_id=uuid4(), sequence=2, messages=tuple(state["messages"][-2:]))
        check = graph._history_evidence_registry(
            ThreadConversation(turns=(turn,)), workspace_id=graph.run.workspace_id
        )
        if forged:
            with pytest.raises(AgentHubError, match="Historical search"):
                await check
        else:
            assert await check == {}


@pytest.mark.asyncio
async def test_default_read_completion_cannot_replay_answer_after_revocation(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from packages.agent_runtime.runtime_service import AgentRunService
    from packages.threads.context import SqlAlchemyThreadContextProvider
    from packages.tools.contracts import ToolResult
    from tests.unit.test_review_history_rag_projection import _legacy
    from tests.unit.test_runtime_rag_evidence_projection import _definition
    from tests.unit.test_t4_thread_history_binding import prepare

    first, state, _, _ = await prepare(threaded=True, legacy=False)
    assert "turn_transcript" not in state and "history_policy" not in state["runtime"]
    payload, binding = _legacy()
    run = first.run
    run.thread_turn_id = uuid4()
    run.effective_knowledge_snapshots = [binding]
    run.effective_wiki_publications = []
    run.thread_history_transcript = run.thread_history_evidence_registry = None
    run.status = "RUNNING"
    state["tool_definitions"]["search_knowledge"] = _definition()
    call = {"name": "search_knowledge", "arguments": {"query": "q"}, "tool_call_id": "x"}
    state.update(pending_tool_calls=[call], proposed_tool_calls=[call])
    first._execute_published_read = AsyncMock(return_value=ToolResult.success(payload["data"]))
    state.update(await first.read_execute(state))
    state.update(await first.observation(state))
    assert "evidence" in state["messages"][-1].content
    session = first.service.session_factory.return_value.__aenter__.return_value
    session.scalar.side_effect = [run, None]
    session.get = AsyncMock(return_value=None)
    session.commit = session.refresh = AsyncMock()
    first.context.request_id = "test"
    first.service._allow_online_effects = AsyncMock(return_value=False)
    monkeypatch.setattr(
        "packages.agent_runtime.runtime_service.append_run_terminal_event",
        AsyncMock(return_value=None),
    )
    await AgentRunService._complete_run(
        first.service,
        first.context,
        run.id,
        status="SUCCEEDED",
        final_output="restricted answer",
        failure_code=None,
        model_step_count=2,
        tool_call_count=1,
        usage_records=[],
        turn_transcript=state.get("turn_transcript"),
        turn_evidence_registry=state.get("turn_evidence_registry"),
    )
    assert run.thread_history_transcript is None
    graph, _, _, _, session, _ = _case()
    graph.run.effective_knowledge_snapshots = [binding]
    turn = SimpleNamespace(id=run.thread_turn_id, user_input=run.input_text, sequence=1)
    session.execute.return_value = [(turn, run)]
    graph.service.thread_context_provider = SqlAlchemyThreadContextProvider(
        graph.service.session_factory
    )
    assert not await graph._authorized_source_ids([run.id], workspace_id=graph.run.workspace_id)
    assert run.thread_history_evidence_registry
    saved = json.dumps(run.thread_history_evidence_registry)
    assert "restricted answer" not in saved and "snippet" not in saved

    graph.context.permissions.add("knowledge_run")
    monkeypatch.setattr(
        "packages.agent_runtime.runtime_graph_history.KnowledgeSnapshotService.resolve_snapshot",
        AsyncMock(return_value=SimpleNamespace(content_hash=binding["snapshot_hash"])),
    )
    ref = payload["data"]["evidence_refs"][0]

    key = tuple(UUID(ref[k]) for k in ("knowledge_base_id", "snapshot_id", "document_revision_id"))
    row = (*key, ref["chunk_id"], uuid4(), "evidence", "ACTIVE", False, {})
    session.execute.side_effect = [
        [(turn, run)],
        [row],
        [(turn, run)],
        [(*row[:7], True, {})],
        [(turn, run)],
    ]
    inherited = {}
    scope = {"workspace_id": graph.run.workspace_id}
    assert await graph._authorized_source_ids([run.id], dependencies=inherited, **scope) == {run.id}
    assert inherited == state["turn_evidence_registry"]
    assert not await graph._authorized_source_ids([run.id], **scope)
    run.final_output = "changed after completion"
    assert not await graph._authorized_source_ids([run.id], **scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ordinary", "empty", "alias", "mismatch", "wiki", "opt_in"])
async def test_default_registry_only_tracks_trusted_dependencies(case):
    from packages.agent_runtime.context.default_history import DEFAULT_SOURCES
    from packages.tools.contracts import ToolResult, ToolSourceKind
    from tests.unit.test_review_history_rag_projection import _legacy
    from tests.unit.test_runtime_rag_evidence_projection import _definition

    graph, state, _, _, _, _ = _case()
    data = _legacy()[0]["data"]
    name = {"ordinary": "lookup", "wiki": "query_wiki"}.get(case, "search_knowledge")
    definition = _definition(identity=name)
    if case == "alias":
        definition = replace(definition, source_kind=ToolSourceKind.MCP)
    elif case == "empty":
        data = {"results": [], "evidence_refs": []}
    elif case == "mismatch":
        data["results"][0]["chunk_id"] = "different"
    elif case == "opt_in":
        state["turn_transcript"] = [ModelMessage("user", "question")]
    state["tool_definitions"][name] = definition
    update = await graph._stage_results(
        state, [{"name": name, "tool_call_id": "x"}], {"x": ToolResult.success(data)}
    )
    if case in {"mismatch", "wiki"}:
        assert update["turn_evidence_registry"] == {DEFAULT_SOURCES: {"blocked": True}}
    else:
        assert "turn_evidence_registry" not in update
