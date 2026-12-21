"""Legacy model replay must not bypass evidence authorization."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.memory_tools import (
    THREAD_HISTORY_SEARCH,
    thread_history_search_definition,
)
from packages.agent_runtime.work_layer import ThreadConversation, ThreadTurnContext
from packages.threads.context import SqlAlchemyThreadContextProvider
from tests.unit.test_review_history_rag_projection import _legacy, _stored
from tests.unit.test_runtime_rag_evidence_projection import _graph


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["permission", "binding", "missing_registry", "zero_hits"])
async def test_legacy_and_search_filter_only_unverifiable_evidence(fault):
    payload, binding = _legacy()
    if fault == "zero_hits":
        payload["data"] = {"results": [], "evidence_refs": []}
    source, run = _stored(payload, binding, None if fault == "missing_registry" else {})
    run.final_output = "private answer"
    run.thread_history_transcript["messages"][-1]["content"] = run.final_output
    plain = SimpleNamespace(
        id=uuid4(),
        thread_history_transcript=None,
        thread_history_evidence_registry=None,
        effective_knowledge_snapshots=[binding],
    )
    turns = (
        ThreadTurnContext(
            "q", "private answer", run_id=run.id, artifact_refs=("private artifact",)
        ),
        ThreadTurnContext("ordinary", "plain answer", run_id=plain.id),
    )
    hits = tuple(
        SimpleNamespace(
            run_id=t.run_id,
            sequence=i,
            user_input=t.user_input,
            final_output=t.final_output,
            matched_terms=("answer",),
        )
        for i, t in enumerate(turns, 1)
    )
    graph = _graph()
    ws, actor = uuid4(), uuid4()
    graph.run = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws,
        created_by=actor,
        thread_id=uuid4(),
        agent_version_id=uuid4(),
        effective_knowledge_snapshots=[] if fault == "binding" else [binding],
    )
    graph.context = SimpleNamespace(
        workspace_id=str(ws),
        user_id=str(actor),
        permissions={"workspace_read", "agent_run", "tool_run"}
        | ({"knowledge_run"} if fault == "binding" else set()),
    )
    session = AsyncMock()
    session.__aenter__.return_value.execute.return_value = [(source, run), (None, plain)]
    graph.service.session_factory = lambda: session
    graph.service.thread_context_max_turns = 10
    provider = SqlAlchemyThreadContextProvider(graph.service.session_factory)
    provider.conversation = AsyncMock(
        return_value=ThreadConversation(turns=turns, turns_available=2)
    )
    provider.search = AsyncMock(return_value=hits)
    graph.service.thread_context_provider = provider
    state = dict(
        run_id=str(graph.run.id),
        agent_version_id=str(graph.run.agent_version_id),
        runtime={"memory": {"thread_history_search": True}},
        tool_definitions={THREAD_HISTORY_SEARCH: thread_history_search_definition()},
    )
    messages, metadata = await graph._thread_history(ws)
    result = await graph._search_thread_history({"query": "answer"}, workspace_id=ws, state=state)
    expected = 2 if fault == "zero_hits" else 1
    assert metadata["turns_included"] == result.data["match_count"] == expected
    assert messages[-1].content == result.data["turns"][-1]["final_output"] == "plain answer"
    assert ("private" in str(messages)) == (expected == 2)
    assert ("private" in str(result.data)) == (expected == 2)
