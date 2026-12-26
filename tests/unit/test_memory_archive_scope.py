"""Offline regression cases for archived tasks and explicit project boundaries."""

import json
from types import SimpleNamespace

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.memory.admission import recover_shared_candidates, shared_candidate_source
from packages.memory.contracts import MemoryCandidate
from packages.memory.extraction import parse_candidates
from packages.memory.service import MemoryAdminService
from packages.memory.store import SqlAlchemyMemoryStore
from tests.unit.test_mem_p1a_governance import OfflineVectors, db  # noqa: F401


@pytest.mark.asyncio
async def test_archive_is_terminal_but_frozen_history_remains_readable(db):  # noqa: F811
    store = SqlAlchemyMemoryStore(db.factory)
    row = db.add("Prepare the weekly release notes")
    frozen = await store.select(**db.keys, query="release", limit=1)
    assert await store.govern_active_memories(**db.keys, max_active=0) == 1
    key = dict(workspace_id=row.workspace_id, memory_id=row.id)
    assert not await store.invalidate(**key)
    admin = MemoryAdminService()
    with pytest.raises(AgentHubError) as error:
        await admin.invalidate(db.adapter, db.context, agent_id=row.agent_id, memory_id=row.id)
    assert error.value.status_code == 409
    row.status = "ACTIVE"
    await db.adapter.flush()
    assert not await store.select(**db.keys, query="release", limit=1)
    # Legacy rows could already have gone through the first half of the bypass.
    row.status = "INVALIDATED"
    await db.adapter.flush()
    assert not await store.reactivate(**key)
    with pytest.raises(AgentHubError):
        await admin.reactivate(db.adapter, db.context, agent_id=row.agent_id, memory_id=row.id)
    assert not await store.record(
        **db.keys,
        source_run_id=None,
        thread_id=None,
        candidates=(MemoryCandidate(content=row.content.upper(), kind="FACT"),),
    )
    assert not await store.select(**db.keys, query="release", limit=1)
    assert (
        await store.load(
            **db.keys, memory_ids=(row.id,), memory_content_hashes={row.id: frozen[0].content_hash}
        )
        == frozen
    )


@pytest.mark.asyncio
async def test_project_boundary_precedes_embedding_and_manual_replacement(db):  # noqa: F811
    vectors = OfflineVectors()
    store = SqlAlchemyMemoryStore(db.factory, embedder=vectors)
    original = db.add("alpha weekly release", scope_tags=["project:alpha", "work"])
    other = db.add("beta weekly release", scope_tags=["project:beta", "work"])
    selected = await store.select(
        **db.keys, query="release", limit=5, active_scope_tags=("work", "project:beta")
    )
    assert [item.id for item in selected] == [other.id]
    assert original.content not in vectors.seen
    assert not await store.supersede(
        workspace_id=original.workspace_id, memory_id=original.id, superseded_by_id=other.id
    )
    service = MemoryAdminService()
    args = dict(agent_id=original.agent_id, supersedes_memory_id=original.id)
    for value in ("replacement for beta", other.content):
        with pytest.raises(AgentHubError) as error:
            await service.create(
                db.adapter, db.context, **args, content=value, scope_tags=["project:beta", "work"]
            )
        assert error.value.code == "MEMORY_SCOPE_CONFLICT"
    assert original.status == "ACTIVE" and other.salience == 1
    new = await service.create(
        db.adapter,
        db.context,
        **args,
        content="new weekly release",
        scope_tags=["work", "project:alpha"],
    )
    assert original.superseded_by_id == new.id and other.status == "ACTIVE"


@pytest.mark.asyncio
async def test_ordinary_invalidation_can_be_reversed_in_owner_partition(db):  # noqa: F811
    store = SqlAlchemyMemoryStore(db.factory)
    original = db.add("Original preference")
    replacement = db.add("Updated preference")
    key = dict(workspace_id=original.workspace_id, memory_id=original.id)
    assert await store.invalidate(**key)
    assert await store.reactivate(**key)
    assert await store.supersede(**key, superseded_by_id=replacement.id)
    assert not await store.invalidate(**key)
    assert not await store.reactivate(**key)


@pytest.mark.parametrize("prefix", ["Draft:", "草稿：", "仅限本项目：", "Do not remember:"])
def test_unscoped_extraction_does_not_promote_draft_excerpt(prefix):
    fact = "Send weekly release notes every Friday."
    source = f"{prefix}\nTeam memory: {fact}"
    candidate = dict(content=fact, kind="FACT", evidence=fact)
    response = SimpleNamespace(content=json.dumps({"memories": [candidate]}))
    assert not parse_candidates(response, user_input=source)
    assert not shared_candidate_source(source)
    assert not recover_shared_candidates([candidate], user_input=source, can_share=True)
    assert parse_candidates(response, user_input=fact)
