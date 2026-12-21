"""K2. PostgreSQL lock barriers for LATEST materialization during variant creation."""

import asyncio
from uuid import UUID

import pytest
from sqlalchemy import func, select, text

from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import EvaluationExperiment, EvaluationExperimentStatus
from packages.knowledge.models import KnowledgeSnapshot, KnowledgeSnapshotItem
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


async def _wait_for_blocked_session(holder, waiter_pid):
    # Do not release the holder until PostgreSQL itself confirms the wait.
    query = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
    while not await holder.scalar(query, {"pid": waiter_pid}):
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("mode", ["first", "reuse", "conflict"])
async def test_latest_holds_draft_until_variant_is_committed(db_factory, mode):
    service = ExperimentService(StaticBuildIdentityProvider("d" * 40))
    snapshots = KnowledgeSnapshotService()
    async with db_factory() as seed:
        base, kb, version = await _latest_agent(seed)
        context = _manager_context(base)
        _, dataset = await _published_version(seed, base)
        pricing = await _pricing(seed, base)
        experiment = await service.create_experiment(
            seed,
            context=context,
            name="K2",
            description=None,
            dataset_version_id=dataset.id,
            split="DEV",
            purpose="DEVELOPMENT",
        )
        bindings = dict(
            context=context,
            experiment_id=experiment.id,
            agent_version_id=version.id,
            pricing_snapshot_id=pricing.id,
        )
        await service.add_variant(seed, **bindings, label="original", ordinal=0)
        # Change membership so that the second variant can hit a fresh hash.
        revision = await _revision(seed, base, kb)
        await seed.commit()

    frozen = asyncio.Event()
    finished = asyncio.Event()

    class PausedWriter(ExperimentService):
        async def _freeze_knowledge(self, session, *args, **kwargs):
            result = await super()._freeze_knowledge(session, *args, **kwargs)
            frozen.set()
            await _wait_for_blocked_session(session, finalizer_pid)
            assert not finished.is_set()
            return result

    async def finalize():
        await frozen.wait()
        await service.finalize_experiment(finalizer, context=context, experiment_id=experiment.id)
        finished.set()

    async with db_factory() as writer, db_factory() as finalizer, db_factory() as competitor:
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        finalizer_pid = await finalizer.scalar(text("SELECT pg_backend_pid()"))
        assert writer_pid != finalizer_pid
        expected = None
        if mode != "first":
            expected = await snapshots.resolve_snapshot(competitor, context, kb.id, "LATEST")
            if mode == "reuse":
                await competitor.commit()

        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            tasks.create_task(finalize())
            adding = tasks.create_task(
                PausedWriter(StaticBuildIdentityProvider("d" * 40)).add_variant(
                    writer, **bindings, label="added", ordinal=1
                )
            )
            if mode == "conflict":
                # Uncommitted winner is invisible to the writer's initial SELECT.
                await _wait_for_blocked_session(competitor, writer_pid)
                await competitor.commit()
        added = adding.result()
        snapshot_id = UUID(added.effective_knowledge_snapshots[0]["snapshot_id"])
        if expected is not None:
            assert snapshot_id == expected.snapshot_id

    async with db_factory() as check:
        ready = await check.get(EvaluationExperiment, experiment.id)
        assert ready.status == EvaluationExperimentStatus.READY
        assert [v["label"] for v in ready.spec_json["variants"]] == ["original", "added"]
        assert (
            await check.scalar(
                select(KnowledgeSnapshotItem.document_revision_id).where(
                    KnowledgeSnapshotItem.snapshot_id == snapshot_id
                )
            )
            == revision.id
        )
        assert (
            await check.scalar(
                select(func.count())
                .select_from(KnowledgeSnapshot)
                .where(KnowledgeSnapshot.knowledge_base_id == kb.id)
            )
            == 2
        )
        await service.verify_ready_bindings(check, ready)


async def test_outer_rollback_removes_snapshot_and_membership(db_factory):
    async with db_factory() as seed:
        base, kb, _ = await _latest_agent(seed)
        await _revision(seed, base, kb)
        await seed.commit()
        context = _manager_context(base)

    async with db_factory() as writer, db_factory() as observer:
        result = await KnowledgeSnapshotService().resolve_snapshot(writer, context, kb.id, "LATEST")
        assert result.item_count == 1
        assert await observer.get(KnowledgeSnapshot, result.snapshot_id) is None
        await writer.rollback()

    async with db_factory() as check:
        assert await check.get(KnowledgeSnapshot, result.snapshot_id) is None
        assert (
            await check.scalar(
                select(KnowledgeSnapshotItem).where(
                    KnowledgeSnapshotItem.snapshot_id == result.snapshot_id
                )
            )
            is None
        )
