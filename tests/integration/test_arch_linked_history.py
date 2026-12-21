"""Replay one prior search without directly including the turn that supplied its excerpt."""

import json
from uuid import UUID

import pytest

from packages.agent_runtime.history_transcript import build_turn_transcript
from packages.agent_runtime.memory_tools import THREAD_HISTORY_SEARCH
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.work_layer import ThreadConversation
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.models import DocumentRevision
from packages.model_gateway.contracts import ModelMessage, ModelToolCall
from tests.integration import test_history_rag_pipeline_m3 as pipeline

pytestmark = pipeline.pytestmark
factory = pipeline.factory


@pytest.mark.asyncio
async def test_indirect_history_rechecks_the_original_revision(factory):
    case = await pipeline._rag_case(factory)
    first, second = await pipeline._two_turns(case)
    current = await pipeline._submit(case, "A later turn")
    assert current.status == "SUCCEEDED"
    ctx = case.context.model_copy(
        update={
            "permissions": case.context.permissions | {"workspace_read", "agent_run", "tool_run"}
        }
    )
    graph = _AgentRunGraph(case.service, ctx, current)
    workspace = current.workspace_id
    call = ModelToolCall(THREAD_HISTORY_SEARCH, {"query": "source"}, "lookup")
    hit = {"sequence": 1, "user_input": first.input_text, "final_output": first.final_output}
    result = json.dumps({"status": "SUCCESS", "data": {"match_count": 1, "turns": [hit]}})
    transcript = build_turn_transcript(
        run_id=UUID(str(second.id)),
        turn_id=UUID(str(second.thread_turn_id)),
        messages=[
            ModelMessage("user", second.input_text),
            ModelMessage("assistant", "", tool_calls=(call,)),
            ModelMessage("tool", result, name=call.name, tool_call_id="lookup"),
            ModelMessage("assistant", second.final_output),
        ],
    )
    async with factory() as session:
        # Model a persisted prior lookup, retaining the original run/turn ownership.
        row = await session.get(AgentRun, second.id)
        row.thread_history_transcript = transcript.to_payload()
        row.thread_history_evidence_registry = {}
        await session.commit()
    async with factory() as session:
        sources = await case.service.thread_context_provider.model_evidence_sources(
            session, workspace_id=workspace, thread_id=current.thread_id, run_ids=[second.id]
        )
    assert sources[second.id] is not None
    conversation = ThreadConversation(turns=(sources[second.id],))
    assert await graph._history_evidence_registry(conversation, workspace_id=workspace) == {}
    assert await graph._authorized_source_ids([second.id], workspace_id=workspace) == {second.id}
    async with factory() as session:
        original = await session.get(DocumentRevision, case.revision.id)
        original.lifecycle_status = "DELETED"
        await session.commit()
    with pytest.raises(AgentHubError):
        await graph._history_evidence_registry(conversation, workspace_id=workspace)
    assert not await graph._authorized_source_ids([second.id], workspace_id=workspace)
