"""History projection must preserve live delivery and reauthorize legacy pairs."""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.history_evidence import validate_history_evidence
from packages.agent_runtime.history_transcript import build_turn_transcript
from packages.agent_runtime.work_layer import ThreadHistorySourceIncompleteError
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import ModelMessage, ModelToolCall
from packages.threads.context import _history_turn_context
from tests.unit.test_runtime_rag_evidence_projection import (
    _definition,
    _graph,
    _identifiers,
    _observation_state,
    _payload,
    _record,
)


@pytest.mark.asyncio
async def test_history_uses_only_projected_pairs_without_changing_live_records():
    graph = _graph()
    graph.run = SimpleNamespace(id=uuid4())
    records = [_record(1, "excluded" * 1000), _record(2, "delivered")]
    state = _observation_state(
        graph,
        definition=_definition(context_budget_bytes=1000),
        payload=_payload(records, [_identifiers(1), _identifiers(2)]),
    )
    state["turn_transcript"] = [ModelMessage("user", "q"), *state["messages"]]
    update = await graph.observation(state)
    live = json.loads(update["messages"][-1].content)
    assert live["evidence_format"] == "rag_records_v1"
    assert live["data"]["results"] == records[1:]
    assert "rag_evidence_registry" not in update
    history = json.loads(update["turn_transcript"][-1].content)
    assert history["evidence_format"] == "rag_view_v1" and history["truncated"]
    (item,) = history["results"]
    assert item == {"id": item["id"], "snippet": "delivered"}
    assert update["turn_evidence_registry"] == {
        item["id"]: {"reference": _identifiers(2), "record": records[1]}
    }


def _legacy():
    record = _record(1)
    del record["snapshot_id"]  # Noncompact builtin records carry it only in the reference.
    ref = _identifiers(1)
    payload = dict(_payload([record], [ref]), evidence_format="rag_records_v1", truncated=False)
    binding = {
        "knowledge_base_id": ref["knowledge_base_id"],
        "snapshot_id": ref["snapshot_id"],
        "snapshot_hash": "a" * 64,
    }
    return payload, binding


def _stored(payload, binding, registry):
    turn = SimpleNamespace(id=uuid4(), user_input="q", sequence=1)
    run = SimpleNamespace(
        id=uuid4(),
        final_output="a",
        tool_call_count=1,
        thread_history_evidence_registry=registry,
        effective_knowledge_snapshots=[binding],
        effective_wiki_publications=[],
    )
    run.thread_history_transcript = build_turn_transcript(
        run_id=run.id,
        turn_id=turn.id,
        messages=(
            ModelMessage("user", "q"),
            ModelMessage("assistant", tool_calls=(ModelToolCall("search_knowledge", {}, "c"),)),
            ModelMessage("tool", json.dumps(payload), name="search_knowledge", tool_call_id="c"),
            ModelMessage("assistant", "a"),
        ),
    ).to_payload()
    return turn, run


def _read(turn, run):
    return _history_turn_context(
        turn, run, (), summary_source_policy=None, approval_run_ids=None, action_run_ids=None
    )


def test_legacy_view_is_stable_detached_and_requires_current_authorization():
    payload, binding = _legacy()
    turn, run = _stored(payload, binding, {})
    original = deepcopy(run.thread_history_transcript)
    restored = _read(turn, run)
    assert restored == _read(turn, run)
    assert run.thread_history_transcript == original and run.thread_history_evidence_registry == {}
    (handle,) = restored.evidence_registry
    assert restored.evidence_registry[handle]["reference"] == _identifiers(1)
    assert json.loads(restored.messages[2].content)["results"] == [
        {"id": handle, "snippet": "evidence"}
    ]

    def verify(current, permissions):
        return validate_history_evidence(
            restored.messages,
            restored.evidence_registry,
            restored.source_knowledge_snapshots,
            current,
            [],
            [],
            permissions,
        )

    grants = {"tool_run", "knowledge_run"}
    assert verify([binding], grants) == restored.evidence_registry
    with pytest.raises(AgentHubError) as denied:
        verify([binding], {"tool_run"})
    assert denied.value.code == "FORBIDDEN"
    with pytest.raises(AgentHubError):
        verify([], grants)


@pytest.mark.parametrize("issue", ["truncated", "missing", "mismatch", "duplicate", "wiki", "null"])
def test_unverifiable_legacy_records_cannot_be_replayed(issue):
    payload, binding = _legacy()
    data = payload["data"]
    if issue == "truncated":
        payload["truncated"] = True
    elif issue == "missing":
        data["evidence_refs"].clear()
    elif issue == "mismatch":
        data["evidence_refs"][0]["chunk_id"] = "different"
    elif issue == "duplicate":
        data["results"] *= 2
        data["evidence_refs"] *= 2
    elif issue == "wiki":
        data["results"][0]["origin"] = "WIKI_DERIVED"
    with pytest.raises(ThreadHistorySourceIncompleteError):
        _read(*_stored(payload, binding, None if issue == "null" else {}))
