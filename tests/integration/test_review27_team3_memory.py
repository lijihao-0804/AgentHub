"""Real PostgreSQL regression cases with local model doubles and isolated fixtures."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from apps.worker.tasks import memories as worker
from apps.worker.tasks.memory_governance import _govern_owner
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.memory.contracts import MemoryCandidate
from packages.memory.models import MemoryExtractionJob, WorkspaceMemory
from packages.memory.service import MemoryAdminService
from packages.memory.store import (
    MAX_ACTIVE_MEMORIES_PER_OWNER,
    SqlAlchemyMemoryStore,
    _lock_partition,
    content_hash,
)
from tests.integration.test_hidden_memory_worker import (
    _job,
    _memory_rows,
    _RecordingAdapter,
    _seed_run,
)
from tests.integration.test_long_term_memory_hardening import TEST_DATABASE_URL, _seed_workspace
from tests.integration.test_long_term_memory_hardening import db_factory as db_factory
from tests.integration.test_long_term_memory_hardening import migrated_database as migrated_database
from tests.integration.test_memory_extraction_recovery import PAYLOAD, candidates, gateway, settings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def test_review27_concurrent_provider_waits_release_the_only_connection(
    db_factory, monkeypatch
):
    workspace, agent = await _seed_workspace(db_factory)
    first, _ = await _seed_run(db_factory, workspace, agent)
    second, _ = await _seed_run(db_factory, workspace, agent)
    skip, _ = await _seed_run(db_factory, workspace, agent, input_text="")
    engine, single = create_database(
        db_factory.kw["bind"].url, pool_size=1, max_overflow=0, pool_timeout=1
    )
    waiting = asyncio.Event()
    release = asyncio.Event()
    entered = []

    class Blocking(_RecordingAdapter):
        async def complete(self, *args):
            entered.append(True)
            if len(entered) == 2:
                waiting.set()
            await release.wait()
            return await super().complete(*args)

    async def run(row):
        await worker._extract_run_memories(
            settings(),
            workspace_id=workspace,
            run_id=row.id,
            request_id=str(uuid4()),
            session_factory=single,
        )

    adapter = Blocking(PAYLOAD)
    gateway(monkeypatch, adapter)
    tasks = [asyncio.create_task(run(row)) for row in (first, second)]
    try:
        try:
            await asyncio.wait_for(waiting.wait(), 10)
            assert engine.pool.checkedout() == 0
            await asyncio.wait_for(asyncio.gather(run(first), run(skip)), 5)
            assert engine.pool.checkedout() == 0
            assert (await _job(single, workspace, skip.id)).status == "SKIPPED"
            assert (await _job(single, workspace, first.id)).status == "RUNNING"
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
        assert len(entered) == adapter.calls == 2
        for row in (first, second):
            assert (await _job(single, workspace, row.id)).status == "COMPLETED"
        (memory,) = await _memory_rows(single, workspace, agent)
        assert memory.salience == 2
    finally:
        await engine.dispose()


async def test_review27_expired_recorder_cannot_write_after_reassignment(db_factory):
    workspace, agent = await _seed_workspace(db_factory)
    run, thread = await _seed_run(db_factory, workspace, agent)
    claim = dict(workspace_id=workspace, run_id=run.id)
    first = await worker._claim_extraction(db_factory, **claim)
    assert await worker._mark_provider_handoff(db_factory, **claim, claim_token=first.claim_token)
    async with db_factory.begin() as session:
        await session.execute(
            update(MemoryExtractionJob)
            .where(MemoryExtractionJob.claim_token == first.claim_token)
            .values(candidate_payload=candidates())
        )
    stats = await worker._reconcile_memory_jobs(
        db_factory,
        workspace_id=workspace,
        enqueue=AsyncMock(),
        now=datetime.now(UTC) + timedelta(minutes=10),
    )
    assert stats["enqueued"] == 1
    second = await worker._claim_extraction(db_factory, **claim)
    assert second.claim_token != first.claim_token
    store = SqlAlchemyMemoryStore(db_factory)
    write = dict(
        workspace_id=workspace,
        agent_id=agent,
        thread_id=thread,
        source_run_id=run.id,
        candidates=(MemoryCandidate("Release day is Friday", "PREFERENCE"),),
    )
    assert not await store.record(**write, extraction_claim_token=first.claim_token)
    assert not await _memory_rows(db_factory, workspace, agent)
    assert await store.record(**write, extraction_claim_token=second.claim_token)
    assert not await store.record(**write, extraction_claim_token=second.claim_token)
    (row,) = await _memory_rows(db_factory, workspace, agent)
    assert row.salience == 1


async def test_review27_idle_governance_and_concurrent_reactivation(db_factory):
    workspace, agent = await _seed_workspace(db_factory)
    owner = uuid4()
    keys = dict(workspace_id=workspace, agent_id=agent, owner_user_id=owner)
    target_id = uuid4()
    async with db_factory.begin() as session:
        for n in range(MAX_ACTIVE_MEMORIES_PER_OWNER + 1):
            content = f"Project reference {n}"
            session.add(
                WorkspaceMemory(
                    **keys,
                    id=target_id if n == 0 else uuid4(),
                    content=content,
                    content_hash=content_hash(content),
                    status="INVALIDATED" if n == 0 else "ACTIVE",
                    salience=10 if n == 0 else 1,
                )
            )
    async with db_factory.begin() as holder:
        await _lock_partition(holder, **keys)
        assert await asyncio.wait_for(_govern_owner(db_factory, workspace, agent, owner), 3) == 0
        # The idle task could not take the partition, so no row should be locked.
        await holder.execute(
            select(WorkspaceMemory.id)
            .where(WorkspaceMemory.workspace_id == workspace)
            .with_for_update(nowait=True)
        )

    ctx = SimpleNamespace(
        workspace_id=str(workspace), user_id=str(owner), permissions={"agent_run"}
    )

    async def restore():
        async with db_factory() as session:
            try:
                row = await MemoryAdminService().reactivate(
                    session, ctx, agent_id=agent, memory_id=target_id
                )
                return row.status
            except AgentHubError as error:
                return error.code

    a, b, _ = await asyncio.wait_for(
        asyncio.gather(restore(), restore(), _govern_owner(db_factory, workspace, agent, owner)),
        10,
    )
    assert {a, b} == {"ACTIVE", "MEMORY_NOT_INVALIDATED"}
    rows = await _memory_rows(db_factory, workspace, agent)
    assert sum(row.status == "ACTIVE" for row in rows) == MAX_ACTIVE_MEMORIES_PER_OWNER
    assert sum(row.provenance.get("archived_reason") == "active_limit" for row in rows) == 1
