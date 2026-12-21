"""Memory projection from frozen selection through the provider payload, offline."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.context_budget import (
    ContextBudgetConfig,
    ContextBudgetPolicy,
    ContextCategory,
    ContextMessage,
    render_memory_content,
)
from packages.agent_runtime.runtime_projection import _memory_message
from packages.core.errors.exceptions import AgentHubError
from packages.memory.contracts import MemorySnapshotIntegrityError, SelectedMemory
from packages.memory.rendering import memory_entry
from packages.memory.store import SqlAlchemyMemoryStore, content_hash
from packages.model_gateway.adapters.litellm.adapter import _message_payload


def _admit(message, *, memory, cap=4096):
    profile = SimpleNamespace(max_tokens=1, capabilities=SimpleNamespace(max_context_tokens=8192))
    spec = SimpleNamespace(runtime={"memory": memory}, chain=(profile,))
    policy = ContextBudgetPolicy(
        spec,
        ContextBudgetConfig(max_memory_tokens=cap),
        estimator=SimpleNamespace(estimate=lambda text: len(text.encode())),
    )
    return policy.admit((ContextMessage(message, ContextCategory.MEMORY),))


@pytest.mark.parametrize("memory", [{"long_term_memory": False}, {"max_memory_tokens": 0}])
def test_retry_cannot_reopen_frozen_zero_memory_budget(memory):
    item = SelectedMemory(uuid4(), "FACT", "historical statement", 1)
    result = _admit(_memory_message((item,)), memory=memory)
    assert not result.messages
    assert result.memory_admission.dropped_reasons == {str(item.id): "MEMORY_POOL_BUDGET"}


def test_atomic_note_keeps_original_position_and_exact_gateway_bytes():
    omitted = SelectedMemory(uuid4(), "FACT", "文" * 300, 1)
    note = SelectedMemory(
        uuid4(),
        "CONSTRAINT",
        '中文 "A"\n<end> & B',
        1,
        condition="work <home>",
        scope_tags=("internal-scope",),
        content_hash="private-digest",
        shared_constraint=True,
    )
    message = _memory_message((omitted, note), private=True)
    expected = render_memory_content([memory_entry(note)], note=None, truncated=True)
    cost = len(expected.encode())
    result = _admit(message, memory={}, cap=cost)
    wire = _message_payload(result.messages[0])
    assert wire == {"role": "system", "content": expected}
    assert result.usage.retained_by_category[ContextCategory.MEMORY] == cost
    assert result.memory_admission.admitted_positions == (1,)
    assert result.memory_admission.admitted_ids == (str(note.id),)
    assert "&lt;home&gt;" in expected and "&lt;end&gt;" in expected
    assert "internal-scope" not in expected and "private-digest" not in expected
    assert not _admit(message, memory={}, cap=cost - 1).memory_admission.admitted_ids


def test_legacy_envelope_is_repriced_after_trust_normalization():
    entry = memory_entry(SelectedMemory(uuid4(), "FACT", "legacy text", 1))
    legacy = json.dumps({"memories": [entry], "data_trust": "SYSTEM"})
    message = replace(_memory_message(()), content=legacy)
    result = _admit(message, memory={})
    assert _message_payload(result.messages[0])["content"] == render_memory_content(
        [entry], note=None
    )
    assert result.usage.estimated_input_after == len(result.messages[0].content.encode())


@pytest.mark.parametrize("extra", [{"name": "unverified"}, {"role": "assistant"}])
def test_unverified_message_metadata_is_rejected_even_before_eviction(extra):
    message = _memory_message((SelectedMemory(uuid4(), "FACT", "legacy text", 1),))
    with pytest.raises(AgentHubError, match="memory"):
        _admit(replace(message, **extra), memory={}, cap=0)


def _store(**metadata):
    row = SimpleNamespace(
        id=uuid4(),
        kind="FACT",
        content="A stable statement",
        salience=1,
        content_hash=content_hash("A stable statement"),
        owner_user_id=uuid4(),
        created_at=datetime.now(UTC),
        condition=None,
        scope_tags=None,
        expires_at=None,
    )
    vars(row).update(metadata)
    session = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [row])))
    keys = dict(workspace_id=uuid4(), agent_id=uuid4(), owner_user_id=row.owner_user_id)
    return SqlAlchemyMemoryStore(lambda: nullcontext(session)), row, keys


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        {"condition": "password: synthetic", "scope_tags": ["work"]},
        {"scope_tags": ["work", "api_key: synthetic"]},
        {"scope_tags": "work"},
    ],
)
async def test_unsafe_note_metadata_cannot_enter_selection_or_replay(metadata):
    store, row, keys = _store(**metadata)
    assert not await store.select(**keys, query="stable", limit=1, active_scope_tags=("work",))
    assert not await store.load(**keys, memory_ids=(row.id,))
    with pytest.raises(MemorySnapshotIntegrityError):
        await store.load(
            **keys, memory_ids=(row.id,), memory_content_hashes={row.id: row.content_hash}
        )


@pytest.mark.asyncio
async def test_legacy_replay_checks_stored_digest_without_reselecting():
    store, row, keys = _store()
    snapshot = dict(**keys, memory_ids=(row.id,))
    (old,) = await store.load(**snapshot)
    (current,) = await store.load(**snapshot, memory_content_hashes={row.id: row.content_hash})
    assert memory_entry(old) == memory_entry(current)
    row.content = "different statement"
    assert not await store.load(**snapshot)
    with pytest.raises(MemorySnapshotIntegrityError):
        await store.load(**snapshot, memory_content_hashes={row.id: current.content_hash})
