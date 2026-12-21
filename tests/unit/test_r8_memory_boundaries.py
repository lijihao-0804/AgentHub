"""R8 regression cases for private memory and reauthorized historical evidence."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from apps.worker.tasks.memories import (
    _deserialize_private_candidates,
    _serialize_private_candidates,
)
from packages.agent_runtime.work_layer import ThreadHistorySourceIncompleteError
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.models import RevisionLifecycleStatus
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.memory.contracts import MemoryCandidate
from packages.memory.extraction import parse_candidates
from packages.memory.store import normalize_candidate
from tests.unit import test_b2_memory_snapshot_replay as replay
from tests.unit.test_b2_long_term_memory import _response
from tests.unit.test_c1_history_memory import _planned
from tests.unit.test_review_history_rag_projection import _legacy, _read, _stored
from tests.unit.test_runtime_rag_evidence_projection import _graph


@pytest.mark.parametrize(
    "secret", ["使用sk-R8SyntheticMarker123456789生成报告", "sk-R8SyntheticMarker123456789仅测试"]
)
def test_private_evidence_adjacent_to_chinese(secret):
    good = "Weekly report on Fridays"
    raw = [dict(content=good, kind="FACT", evidence=e) for e in (secret, good)]
    source = secret + " " + good
    expected = (MemoryCandidate(**raw[1]),)
    assert parse_candidates(_response(json.dumps({"memories": raw})), user_input=source) == expected
    assert _deserialize_private_candidates(raw, user_input=source) == expected
    assert _serialize_private_candidates(tuple(MemoryCandidate(**c) for c in raw)) == raw[1:]
    assert normalize_candidate(MemoryCandidate(**raw[0])) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "snapshot", [{"memory_ids": []}, {"selected_at": "2026-09-22T00:00:00+00:00"}]
)
async def test_partial_snapshot_cannot_reselect_or_silently_drop_memories(snapshot):
    selector = replay._RecordingSelector(replay._some(1))
    with pytest.raises(AgentHubError) as error:
        await replay._memories(
            replay._graph(selector, snapshot=snapshot),
            replay._spec(long_term_memory=True),
            workspace_id=uuid4(),
            agent_id=uuid4(),
        )
    assert error.value.code == "AGENT_MEMORY_SNAPSHOT_INTEGRITY_ERROR"
    assert selector.select_calls == 0 and not selector.load_calls


def test_inference_cannot_replace_missing_snapshot_ids_with_checkpoint_ids():
    graph, state, _ = _planned(1)
    graph.run.effective_memory_snapshot = {"selected_at": "2026-09-22T00:00:00+00:00"}
    with pytest.raises(AgentHubError) as error:
        graph._admit_context(state)
    assert error.value.code == "AGENT_HISTORY_CONTEXT_INSUFFICIENT"


def test_error_cannot_smuggle_unregistered_records():
    payload, binding = _legacy()
    error = dict(status="ERROR", trust="UNTRUSTED", error_code="FAILED", message="Failed")
    assert not _read(*_stored(error, binding, {})).evidence_registry
    with pytest.raises(ThreadHistorySourceIncompleteError):
        _read(*_stored(dict(error, data=payload["data"]), binding, {}))


@pytest.mark.asyncio
async def test_replay_rechecks_source_position_even_when_quote_and_ids_match(monkeypatch):
    payload, binding = _legacy()
    record = payload["data"]["results"][0]
    record["locator"] = {"type": "slide", "slide": 2}
    turn = _read(*_stored(payload, binding, {}))
    ref = payload["data"]["evidence_refs"][0]
    workspace = uuid4()
    graph = _graph()
    graph.context = SimpleNamespace(
        workspace_id=str(workspace), permissions={"knowledge_run", "tool_run"}
    )
    graph.run = SimpleNamespace(effective_knowledge_snapshots=[binding])
    session = AsyncMock()
    graph.service.session_factory = lambda: session
    monkeypatch.setattr(
        KnowledgeSnapshotService,
        "resolve_snapshot",
        AsyncMock(return_value=SimpleNamespace(content_hash=binding["snapshot_hash"])),
    )
    locator = dict(record["locator"], private="hidden")
    row = (
        UUID(ref["knowledge_base_id"]),
        UUID(ref["snapshot_id"]),
        UUID(ref["document_revision_id"]),
        ref["chunk_id"],
        record["document_id"],
        record["snippet"],
        RevisionLifecycleStatus.ACTIVE,
        False,
        locator,
    )

    async def rows(statement):
        return [row[: len(statement.selected_columns)]]

    session.__aenter__.return_value.execute.side_effect = rows
    history = SimpleNamespace(turns=[turn])
    assert (
        await graph._history_evidence_registry(history, workspace_id=workspace)
        == turn.evidence_registry
    )
    locator["slide"] = 3
    with pytest.raises(AgentHubError) as error:
        await graph._history_evidence_registry(history, workspace_id=workspace)
    assert error.value.code == "AGENT_HISTORY_SNAPSHOT_INVALID"
