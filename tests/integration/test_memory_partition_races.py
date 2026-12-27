"""Use a disposable loopback database or the fully verified isolated test stack."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateIndex, CreateSchema, CreateTable, DropSchema

from apps.worker.tasks.memories import (
    _claim_extraction,
    _deserialize_private_candidates,
    _finish_extraction,
    _mark_provider_handoff,
    _reconcile_memory_jobs,
    _serialize_private_candidates,
    _try_own_extraction,
)
from packages.memory.contracts import MemoryCandidate, MemorySnapshotIntegrityError
from packages.memory.models import MemoryContribution, MemoryExtractionJob, WorkspaceMemory
from packages.memory.rendering import memory_entry
from packages.memory.service import MemoryAdminService
from packages.memory.store import SqlAlchemyMemoryStore, content_hash
from tests.unit.test_memory_atomic_admission import _admit, _admitted_memory_items

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def bank():
    raw = os.getenv("AGENTHUB_TEST_DATABASE_URL")
    if raw and (make_url(raw).database or "").startswith("ah_test_"):
        from tests.support.worker_guard import validate

        validate(os.environ)
    elif not raw or not (make_url(raw).database or "").startswith(("mem_", "p0_test_")):
        pytest.skip("Requires disposable local mem_* or p0_test_* database")
    url = make_url(raw)
    assert url.host == "127.0.0.1" and url.drivername == "postgresql+asyncpg" and not url.query
    schema = "mem_" + uuid4().hex
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema, "statement_timeout": "15000"}}
    )
    keys = dict(workspace_id=uuid4(), agent_id=uuid4(), owner_user_id=uuid4())
    try:
        async with engine.begin() as conn:
            await conn.execute(CreateSchema(schema))
            for model in (WorkspaceMemory, MemoryContribution, MemoryExtractionJob):
                await conn.execute(CreateTable(model.__table__, include_foreign_key_constraints=[]))
                for idx in model.__table__.indexes:
                    await conn.execute(CreateIndex(idx))
            await conn.execute(text("CREATE TABLE agents (workspace_id uuid, id uuid)"))
            await conn.execute(text("INSERT INTO agents VALUES (:workspace_id,:agent_id)"), keys)
        yield async_sessionmaker(engine, expire_on_commit=False), keys
    finally:
        try:
            async with engine.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        finally:
            await engine.dispose()


async def race(*jobs):
    barrier = asyncio.Barrier(len(jobs))

    async def run(job):
        await barrier.wait()
        return await job

    results = await asyncio.gather(*(run(job) for job in jobs), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


async def test_manual_and_extraction_reinforce_once(bank):
    factory, keys = bank
    store = SqlAlchemyMemoryStore(factory)
    ctx = SimpleNamespace(
        workspace_id=str(keys["workspace_id"]),
        user_id=str(keys["owner_user_id"]),
        permissions={"agent_run"},
    )
    content = "Reports use UTC timestamps"

    async def manual():
        async with factory() as session:
            await MemoryAdminService().create(
                session, ctx, agent_id=keys["agent_id"], content=content
            )

    runs = [uuid4() for _ in range(4)]
    await race(
        *(manual() for _ in range(6)),
        *(
            store.record(
                **keys,
                thread_id=None,
                source_run_id=run,
                candidates=(MemoryCandidate(content, "FACT"),),
            )
            for run in runs * 3
        ),
    )
    async with factory() as session:
        assert (await session.scalars(select(WorkspaceMemory))).one().salience == 10
        assert set(await session.scalars(select(MemoryContribution.agent_run_id))) == set(runs)


@pytest.mark.parametrize("shared", [True, False])
async def test_owner_cap_during_archival(bank, shared):
    factory, keys = bank
    if shared:
        keys["owner_user_id"] = None
    store = SqlAlchemyMemoryStore(factory)
    async with factory.begin() as session:
        for i in range(100):
            content = f"Archived project number {i}"
            session.add(
                WorkspaceMemory(**keys, content=content, content_hash=content_hash(content))
            )
    await race(
        *(
            store.record(
                **keys,
                thread_id=None,
                source_run_id=uuid4(),
                candidates=(MemoryCandidate(f"New project number {i}", "FACT"),),
            )
            for i in range(12)
        ),
        *(store.govern_active_memories(**keys) for _ in range(4)),
    )
    async with factory() as session:
        rows = (await session.scalars(select(WorkspaceMemory))).all()
        assert len(rows) == 112
        assert sum(row.status == "ACTIVE" for row in rows) == 100
        assert sum(row.provenance.get("archived_reason") == "active_limit" for row in rows) == 12


async def test_handoff_race_and_uncertain_recovery(bank):
    factory, keys = bank
    args = dict(workspace_id=keys["workspace_id"], run_id=uuid4())
    async with factory() as owner:
        assert await _try_own_extraction(owner, **args)
        # Contend with an existing short claim transaction.
        assert not any(await race(*(_claim_extraction(factory, **args) for _ in range(6))))
    claims = await race(*(_claim_extraction(factory, **args) for _ in range(6)))
    (job,) = [claimed for claimed in claims if claimed is not None]
    results = await race(
        *(_claim_extraction(factory, **args) for _ in range(6)),
        *(_mark_provider_handoff(factory, **args, claim_token=job.claim_token) for _ in range(6)),
    )
    assert not any(results[:6]) and sum(results[6:]) == 1
    assert await _claim_extraction(factory, **args) is None
    enqueue = AsyncMock()
    stats = await _reconcile_memory_jobs(
        factory, enqueue=enqueue, now=datetime.now(UTC) + timedelta(minutes=10)
    )
    assert stats["unknown"] == 1
    enqueue.assert_not_awaited()
    assert await _claim_extraction(factory, **args) is None
    async with factory() as session:
        row = (await session.scalars(select(MemoryExtractionJob))).one()
        assert (row.status, row.failure_code) == ("FAILED", "MEMORY_EXTRACTION_OUTCOME_UNKNOWN")


async def test_archived_snapshot_exact_text_and_constraint(bank):
    factory, keys = bank
    store = SqlAlchemyMemoryStore(factory)

    async def write(owner, content, kind):
        return (
            await store.record(
                **(keys | dict(owner_user_id=owner)),
                thread_id=None,
                source_run_id=uuid4(),
                candidates=(MemoryCandidate(content, kind),),
            )
        )[0]

    owner = keys["owner_user_id"]
    rule = await write(None, "Economy flights only", "CONSTRAINT")
    await write(owner, "Prefer first class flights", "PREFERENCE")
    fact = await write(owner, "Reports use UTC", "FACT")
    mixed = dict(**keys, include_shared_constraints=True)
    hits = await store.select(**mixed, query="flights reports", limit=8)
    entries = [memory_entry(item) for item in hits]
    admitted = _admitted_memory_items(_admit({"memories": entries}, context=8192, memory_pool=2048))
    assert [entry["id"] for entry in admitted] == [str(rule), str(fact)]
    frozen = dict(
        memory_ids=(rule, fact), memory_content_hashes={item.id: item.content_hash for item in hits}
    )
    await store.govern_active_memories(**keys, max_active=0)
    assert [memory_entry(item) for item in await store.load(**mixed, **frozen)] == entries
    legacy = {fact: content_hash("Reports use UTC")}
    assert await store.load(**keys, memory_ids=(fact,), memory_content_hashes=legacy)
    with pytest.raises(MemorySnapshotIntegrityError):
        await store.load(
            **keys, memory_ids=(fact,), memory_content_hashes={**legacy, str(fact): "0" * 64}
        )
    async with factory.begin() as session:
        await session.execute(
            update(WorkspaceMemory)
            .where(WorkspaceMemory.id == fact)
            .values(content="Reports use utc")
        )
    with pytest.raises(MemorySnapshotIntegrityError):
        await store.load(**mixed, **frozen)


async def test_failed_second_semantic_batch_preserves_lexical_snapshot(bank):
    factory, keys = bank
    async with factory.begin() as session:
        for i in range(257):
            content = "Window seat required" if i == 0 else f"Hotel number {i}"
            session.add(
                WorkspaceMemory(**keys, content=content, content_hash=content_hash(content))
            )
        for extra in (dict(owner_user_id=uuid4()), dict(scope_tags=["home"])):
            session.add(
                WorkspaceMemory(
                    **(keys | extra),
                    content="Excluded window",
                    content_hash=content_hash("Excluded window"),
                )
            )

    class BrokenBatch:
        def __init__(self):
            self.seen = []

        def embed_query(self, query):
            return (1.0, 0.0)

        def embed_documents(self, texts):
            self.seen.extend(texts)
            if len(self.seen) > 256:
                raise RuntimeError("offline batch failure")
            return [(1.0, 0.0)] + [(0.0, 1.0)] * (len(texts) - 1)

    vectors = BrokenBatch()
    hybrid = SqlAlchemyMemoryStore(factory, embedder=vectors)
    args = dict(**keys, query="window", limit=8)
    lexical = await SqlAlchemyMemoryStore(factory).select(**args)
    assert await hybrid.select(**args) == lexical
    assert lexical[0].content == "Window seat required"
    assert len(vectors.seen) == 257 and "Excluded window" not in vectors.seen
    frozen = dict(
        memory_ids=tuple(item.id for item in lexical),
        memory_content_hashes={str(item.id): item.content_hash for item in lexical},
    )
    assert await hybrid.load(**keys, **frozen) == lexical
    assert len(vectors.seen) == 257
    with pytest.raises(MemorySnapshotIntegrityError):
        await hybrid.load(**(keys | dict(owner_user_id=uuid4())), **frozen)


async def test_manual_insert_also_enforces_cap(bank):
    factory, keys = bank
    ctx = SimpleNamespace(
        workspace_id=str(keys["workspace_id"]),
        user_id=str(keys["owner_user_id"]),
        permissions={"agent_run"},
    )
    async with factory.begin() as session:
        for i in range(100):
            content = f"Project reference {i}"
            session.add(
                WorkspaceMemory(**keys, content=content, content_hash=content_hash(content))
            )
    async with factory() as session:
        await MemoryAdminService().create(
            session, ctx, agent_id=keys["agent_id"], content="Latest project reference"
        )
    assert await SqlAlchemyMemoryStore(factory).govern_active_memories(**keys) == 0


async def test_recovered_payload_cannot_resurrect_archived_contribution(bank):
    factory, keys = bank
    store = SqlAlchemyMemoryStore(factory)
    args = dict(workspace_id=keys["workspace_id"], run_id=uuid4())
    content = "Prepare reports in UTC"
    candidates = (MemoryCandidate(content, "FACT", evidence=content),)
    job = await _claim_extraction(factory, **args)
    assert await _mark_provider_handoff(factory, **args, claim_token=job.claim_token)
    async with factory.begin() as session:
        await session.execute(
            update(MemoryExtractionJob)
            .where(MemoryExtractionJob.claim_token == job.claim_token)
            .values(candidate_payload=_serialize_private_candidates(candidates))
        )
    write = dict(**keys, thread_id=None, source_run_id=args["run_id"])
    (original,) = await store.record(**write, candidates=candidates)
    # Worker disappears after recording but before marking the job complete.
    assert await _claim_extraction(factory, **args) is None
    enqueue = AsyncMock()
    stats = await _reconcile_memory_jobs(
        factory, enqueue=enqueue, now=datetime.now(UTC) + timedelta(minutes=10)
    )
    assert stats["enqueued"] == 1 and enqueue.await_args.kwargs["run_id"] == args["run_id"]
    recovered = await _claim_extraction(factory, **args)
    assert recovered.claim_token != job.claim_token
    assert not await _mark_provider_handoff(factory, **args, claim_token=recovered.claim_token)
    with pytest.raises(ValueError):
        _deserialize_private_candidates(recovered.candidate_payload, user_input="Other turn")
    restored = _deserialize_private_candidates(recovered.candidate_payload, user_input=content)
    results = await race(
        store.govern_active_memories(**keys, max_active=0),
        *(store.record(**write, candidates=restored) for _ in range(8)),
    )
    assert results == [1] + [()] * 8
    assert await store.record(**write, candidates=restored) == ()
    await _finish_extraction(factory, **args, claim_token=recovered.claim_token, status="COMPLETED")
    assert await _claim_extraction(factory, **args) is None
    async with factory() as session:
        row = (await session.scalars(select(WorkspaceMemory))).one()
        assert (row.id, row.salience, row.status) == (original, 1, "SUPERSEDED")
