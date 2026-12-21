"""C05 PostgreSQL transaction boundaries for LATEST and experiment publication.

Snapshot creation releases only its own savepoint. Variant creation and finalization
lock the experiment before reading bindings and own their session commits. When
joined to a caller transaction those commits must release only session savepoints.
"""

from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperiment, EvaluationExperimentVariant
from packages.knowledge.models import KnowledgeBase, KnowledgeSnapshot, KnowledgeSnapshotItem
from packages.knowledge.snapshots import KnowledgeSnapshotService
from tests.integration.test_m7b_experiments import (
    TEST_DATABASE_URL,
    _latest_agent,
    _manager_context,
    _pricing,
    _published_version,
    _revision,
)
from tests.integration.test_m7b_experiments import db_factory as db_factory
from tests.integration.test_m7b_experiments import migrated_database as migrated_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="Requires disposable PostgreSQL"),
]


async def _draft(db_factory, service):
    """Commit a variant, then make LATEST differ from its frozen empty membership."""
    async with db_factory() as seed:
        base, kb, version = await _latest_agent(seed)
        context = _manager_context(base)
        _, dataset = await _published_version(seed, base)
        pricing = await _pricing(seed, base)
        draft = await service.create_experiment(
            seed,
            context=context,
            name="C05 rollback",
            description="original",
            dataset_version_id=dataset.id,
            split="DEV",
            purpose="DEVELOPMENT",
        )
        binding = dict(
            context=context,
            experiment_id=draft.id,
            agent_version_id=version.id,
            pricing_snapshot_id=pricing.id,
        )
        original = await service.add_variant(seed, **binding, label="original", ordinal=0)
        revision = await _revision(seed, base, kb)
        await seed.commit()
        return binding, kb.id, revision.id, original


async def _only_original(session, kb_id, original):
    variants = await session.scalars(
        select(EvaluationExperimentVariant).where(
            EvaluationExperimentVariant.experiment_id == original.experiment_id
        )
    )
    stored = variants.one()
    assert stored.id == original.id
    assert stored.variant_hash == original.variant_hash
    assert stored.effective_knowledge_snapshots == original.effective_knowledge_snapshots
    frozen = original.effective_knowledge_snapshots[0]
    snapshots = await session.scalars(
        select(KnowledgeSnapshot).where(KnowledgeSnapshot.knowledge_base_id == kb_id)
    )
    snapshot = snapshots.one()
    assert snapshot.id == UUID(frozen["snapshot_id"])
    assert snapshot.content_hash == frozen["snapshot_content_hash"]
    assert (
        await session.scalar(
            select(KnowledgeSnapshotItem.snapshot_id).where(
                KnowledgeSnapshotItem.knowledge_base_id == kb_id
            )
        )
        is None
    )


async def _unpublished(session, kb_id, original):
    draft = await session.get(EvaluationExperiment, original.experiment_id)
    assert draft.status == "DRAFT"
    assert draft.spec_json is None and draft.spec_hash is None
    assert draft.description == "original"
    await _only_original(session, kb_id, original)


async def test_snapshot_rollback_keeps_outer_write(db_factory):
    async with db_factory() as seed:
        base, kb, _ = await _latest_agent(seed)
        await _revision(seed, base, kb)
        await seed.commit()
        context = _manager_context(base)

    async with db_factory.begin() as writer:
        marker = KnowledgeBase(workspace_id=kb.workspace_id, name="C05 outer write")
        writer.add(marker)
        savepoint = await writer.begin_nested()
        result = await KnowledgeSnapshotService().resolve_snapshot(writer, context, kb.id, "LATEST")
        assert result.item_count == 1
        assert savepoint.is_active
        await savepoint.rollback()
        assert await writer.get(KnowledgeSnapshot, result.snapshot_id) is None

    async with db_factory() as check:
        assert await check.get(KnowledgeBase, marker.id) is not None
        assert await check.get(KnowledgeSnapshot, result.snapshot_id) is None
        assert (
            await check.scalar(
                select(KnowledgeSnapshotItem.snapshot_id).where(
                    KnowledgeSnapshotItem.snapshot_id == result.snapshot_id
                )
            )
            is None
        )


async def test_variant_unique_conflict_rolls_back_new_latest(db_factory):
    service = ExperimentService(StaticBuildIdentityProvider("d" * 40))
    binding, kb_id, _, original = await _draft(db_factory, service)
    async with db_factory() as writer:
        # The duplicate label fails at flush after LATEST released its savepoint.
        with pytest.raises(AgentHubError) as error:
            await service.add_variant(writer, **binding, label="original", ordinal=1)
        assert error.value.code == "EVALUATION_VARIANT_CONFLICT"
        assert not writer.in_transaction()
        async with db_factory() as observer:
            await _unpublished(observer, kb_id, original)


async def test_outer_rollback_after_variant_and_ready_commits(db_factory):
    service = ExperimentService(StaticBuildIdentityProvider("d" * 40))
    binding, kb_id, revision_id, original = await _draft(db_factory, service)
    async with db_factory() as owner:
        outer = await owner.begin()
        connection = await owner.connection()
        async with AsyncSession(
            bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as writer:
            added = await service.add_variant(writer, **binding, label="second", ordinal=1)
            snapshot_id = UUID(added.effective_knowledge_snapshots[0]["snapshot_id"])
            await service.finalize_experiment(
                writer, context=binding["context"], experiment_id=original.experiment_id
            )
        assert outer.is_active
        ready = await owner.get(EvaluationExperiment, original.experiment_id)
        assert ready.status == "READY" and ready.spec_hash
        assert [v["label"] for v in ready.spec_json["variants"]] == ["original", "second"]
        assert (
            await owner.scalar(
                select(KnowledgeSnapshotItem.document_revision_id).where(
                    KnowledgeSnapshotItem.snapshot_id == snapshot_id
                )
            )
            == revision_id
        )
        await service.verify_ready_bindings(owner, ready)
        async with db_factory() as observer:
            await _unpublished(observer, kb_id, original)
        await outer.rollback()

    async with db_factory() as check:
        await _unpublished(check, kb_id, original)


@pytest.mark.parametrize("operation", ["add", "finalize"])
async def test_dirty_cached_draft_cannot_overwrite_committed_ready(db_factory, operation):
    service = ExperimentService(StaticBuildIdentityProvider("d" * 40))
    binding, kb_id, _, original = await _draft(db_factory, service)
    scope = dict(context=binding["context"], experiment_id=original.experiment_id)
    async with db_factory() as late:
        cached = await service.get_experiment(late, **scope)
        await late.commit()
        async with db_factory() as winner:
            ready = await service.finalize_experiment(winner, **scope)
            frozen_hash, frozen_spec = ready.spec_hash, ready.spec_json
        assert cached.status == "DRAFT"
        cached.description = "stale edit"
        with late.no_autoflush, pytest.raises(AgentHubError) as error:
            if operation == "add":
                await service.add_variant(late, **binding, label="late", ordinal=1)
            else:
                await service.finalize_experiment(late, **scope)
        assert error.value.code == "EVALUATION_EXPERIMENT_IMMUTABLE"
        assert error.value.status_code == 409
        assert cached in late.dirty and cached.description == "stale edit"
        await late.rollback()

    async with db_factory() as check:
        stored = await check.get(EvaluationExperiment, original.experiment_id)
        assert stored.status == "READY" and stored.description == "original"
        assert stored.spec_hash == frozen_hash and stored.spec_json == frozen_spec
        await service.verify_ready_bindings(check, stored)
        await _only_original(check, kb_id, original)
