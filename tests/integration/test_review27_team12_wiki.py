"""Wiki lifecycle checks using the externally migrated, isolated PG test fixture."""

import pytest
from sqlalchemy import update

from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.models import Document
from packages.knowledge.snapshots import KnowledgeSnapshotService
from packages.wiki.service import WikiService
from tests.integration.test_wiki_lifecycle import (
    _claim,
    _compile,
    _execute,
    _pages,
    _publish,
    db_factory,
    pytestmark,
)
from tests.support.wiki import FakeCompiler, add_source, seed_details, seed_wiki

__all__ = ["db_factory", "pytestmark"]


@pytest.mark.asyncio
async def test_latest_can_republish_after_document_supersession(db_factory):
    context, kb, profile, revisions = await seed_wiki(db_factory)
    old, _ = await _compile(db_factory, context, kb, profile)
    await _publish(db_factory, context, kb, old.id)
    first, second = seed_details(context.workspace_id).document_ids
    async with db_factory() as session:
        await session.execute(
            update(Document).where(Document.id == first).values(superseded_by_document_id=second)
        )
        await session.commit()
        with pytest.raises(AgentHubError) as exc:
            await WikiService().sources(session, context, old, require_current=True)
        assert exc.value.code == "WIKI_STALE"
        assert {r.id for r in await WikiService().sources(session, context, old)} == set(revisions)
        general = await KnowledgeSnapshotService().create_current_snapshot(session, context, kb)
        assert general.snapshot_id == old.source_snapshot_id
    new, _ = await _compile(db_factory, context, kb, profile)
    await _publish(db_factory, context, kb, new.id)
    assert new.source_snapshot_id != old.source_snapshot_id
    async with db_factory() as session:
        sources = await WikiService().sources(session, context, new, require_current=True)
        assert [r.id for r in sources] == [revisions[1]]
    assert await _pages(db_factory, context, kb, old.id)


@pytest.mark.asyncio
async def test_revoked_anchor_hidden_in_preview_and_rejected_before_enqueue(db_factory):
    context, kb, profile, revisions = await seed_wiki(db_factory)
    snapshots = KnowledgeSnapshotService()
    service = WikiService()
    async with db_factory() as session:
        pin = await snapshots.create_current_snapshot(session, context, kb)
        before = await snapshots.preview_chunks(session, context, kb, pin.snapshot_id)
        assert before["total"] == 2
        group = [dict(chunk_id=c["chunk_id"], quote=c["text"]) for c in before["items"]]
        await service.request(session, context, kb, profile, manual_conflict_groups=[group])
        await service.revoke_source(session, context, kb, revisions[0])
        after = await snapshots.preview_chunks(session, context, kb, pin.snapshot_id)
        assert after["total"] == 1
        assert after["items"][0]["document_revision_id"] == revisions[1]
        with pytest.raises(AgentHubError) as exc:
            await service.request(session, context, kb, profile, manual_conflict_groups=[group])
        assert (exc.value.code, exc.value.status_code) == ("WIKI_INVALID_DECLARED_CONFLICT", 422)


@pytest.mark.asyncio
async def test_basic_compilation_not_limited_by_model_review_budget(db_factory):
    context, kb, profile, _ = await seed_wiki(db_factory)
    await add_source(db_factory, context, kb, "Retention period is 3 years.")

    class ManyClaims(FakeCompiler):
        async def extract(self, context, chunks):
            payload, usage = await super().extract(context, chunks)
            return {
                "claims": [dict(payload["claims"][0], predicate=f"fact {i}") for i in range(67)]
            }, usage

    basic, _ = await _compile(db_factory, context, kb, profile, ManyClaims())
    pages = await _pages(db_factory, context, kb, basic.id)
    assert sum(len(p["claims"]) for p in pages) == 201
    async with db_factory() as session:
        model = await WikiService().request(session, context, kb, profile, review_mode="MODEL")
    claim = await _claim(db_factory, model.id)
    with pytest.raises(AgentHubError) as exc:
        await _execute(db_factory, context, claim, ManyClaims())
    assert exc.value.code == "WIKI_REVIEW_CAPACITY_EXCEEDED"
