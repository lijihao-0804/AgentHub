"""Run against a temporary PostgreSQL database only."""

import pytest

from packages.agent_runtime.memory_tools import (
    THREAD_HISTORY_SEARCH,
    thread_history_search_definition,
)
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.knowledge.models import DocumentRevision
from tests.integration import test_history_rag_pipeline_m3 as pipeline

pytestmark = pipeline.pytestmark
factory = pipeline.factory


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "compact_v1", "onyx_v1"])
async def test_old_window_and_scoped_search_reauthorize_recorded_answers(factory, mode):
    case = await pipeline._rag_case(factory, mode)
    first, current = await pipeline._two_turns(case)
    ctx = case.context.model_copy(
        update={"permissions": case.context.permissions | {"workspace_read"}}
    )
    graph = _AgentRunGraph(case.service, ctx, current)
    state = dict(
        run_id=str(current.id),
        agent_version_id=str(current.agent_version_id),
        runtime={"memory": {"thread_history_search": True}},
        tool_definitions={THREAD_HISTORY_SEARCH: thread_history_search_definition()},
    )

    async def check(allowed):
        messages, metadata = await graph._thread_history(current.workspace_id)
        result = await graph._search_thread_history(
            {"query": "source", "mode": "keyword"}, workspace_id=current.workspace_id, state=state
        )
        assert metadata["turns_included"] == result.data["match_count"] == int(allowed)
        if allowed:
            assert (
                messages[-1].content
                == result.data["turns"][0]["final_output"]
                == first.final_output
            )
        else:
            assert not messages and not result.data["turns"]

    await check(True)
    graph.context = ctx.model_copy(update={"permissions": ctx.permissions - {"knowledge_run"}})
    await check(False)
    graph.context = ctx
    # Mutate only the stored Run, keeping the graph's detached copy unchanged.
    async with factory() as session:
        persisted = await session.get(AgentRun, current.id)
        persisted.effective_knowledge_snapshots = []
        await session.commit()
    await check(False)
    async with factory() as session:
        persisted = await session.get(AgentRun, current.id)
        persisted.effective_knowledge_snapshots = current.effective_knowledge_snapshots
        await session.commit()
    await check(True)
    async with factory() as session:
        revision = await session.get(DocumentRevision, case.revision.id)
        revision.lifecycle_status = "DELETED"
        await session.commit()
    await check(False)
    conversation = await case.service.thread_context_provider.conversation(
        workspace_id=current.workspace_id,
        thread_id=current.thread_id,
        before_run_id=current.id,
        max_turns=1,
    )
    assert conversation.turns[0].final_output == first.final_output
