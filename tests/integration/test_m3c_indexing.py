from __future__ import annotations

import os
import re
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from qdrant_client import QdrantClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.worker.tasks.knowledge import _process_knowledge_ingestion
from packages.control_plane.models import Organization, User, Workspace
from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.knowledge.adapters.fakes import (
    DeterministicFakeDenseEmbedder,
    DeterministicFakeSparseEncoder,
)
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.blob_store import LocalBlobStore
from packages.knowledge.contracts import KnowledgeProviderError, VectorRecord, VectorScope
from packages.knowledge.ingestion import (
    claim_ingestion_job,
    finalize_ingestion_ready,
    reconcile_ingestion_jobs,
)
from packages.knowledge.models import (
    Document,
    DocumentChunk,
    DocumentRevision,
    DocumentVectorCache,
    IngestionJob,
    IngestionJobStatus,
    IngestionStage,
    KnowledgeBase,
    RevisionIngestionStatus,
    RevisionLifecycleStatus,
)
from packages.knowledge.point_ids import deterministic_point_id
from tests.support.knowledge import fake_indexing_components

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
TEST_QDRANT_URL = os.environ.get("AGENTHUB_TEST_QDRANT_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not TEST_DATABASE_URL or not TEST_QDRANT_URL,
        reason="Set AGENTHUB_TEST_DATABASE_URL and AGENTHUB_TEST_QDRANT_URL for M3-C integration.",
    ),
]


def async_database_url(database_url: str) -> str:
    if database_url.startswith("postgresql://"):
        return database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    return database_url


class RecordingQueue:
    def __init__(self) -> None:
        self.job_ids: list[UUID] = []

    async def enqueue(self, job_id: UUID) -> None:
        self.job_ids.append(job_id)


class RecordingTraceSink:
    def __init__(self) -> None:
        self.started: list[tuple[str, dict[str, object]]] = []
        self.ended: list[tuple[str, dict[str, object]]] = []

    async def start_span(self, name: str, attributes=None):
        self.started.append((name, dict(attributes or {})))
        sink = self

        class Span:
            async def end(self, *, attributes=None, status="ok", failure_code=None):
                sink.ended.append(
                    (
                        name,
                        {
                            **dict(attributes or {}),
                            "status": status,
                            "failure_code": failure_code,
                        },
                    )
                )

        return Span()


class FailingTraceSink:
    async def start_span(self, name: str, attributes=None):
        del name, attributes

        class Span:
            async def end(self, **kwargs):
                del kwargs
                raise RuntimeError("trace backend unavailable")

        return Span()


@pytest.fixture(scope="session", autouse=True)
def isolated_blob_root() -> Path:
    root = Path(os.environ.get("AGENTHUB_BLOB_ROOT", ""))
    isolation_id = os.environ.get("AGENTHUB_TEST_ISOLATION_ID", "")
    if not (
        re.fullmatch(r"[0-9a-f]{32}", isolation_id)
        and root.is_absolute()
        and root.name == f"ah_test_{isolation_id}"
        and root.is_dir()
        and root.resolve() == root
    ):
        pytest.fail("M3-C requires an existing isolated blob directory")
    return root


@pytest.fixture
def blob_root(isolated_blob_root: Path) -> Iterator[Path]:
    with TemporaryDirectory(dir=isolated_blob_root, prefix="m3c-") as directory:
        yield Path(directory)


@pytest.fixture(scope="session")
def migrated_database() -> None:
    previous = os.environ.get("AGENTHUB_DATABASE_URL")
    os.environ["AGENTHUB_DATABASE_URL"] = TEST_DATABASE_URL
    try:
        command.upgrade(Config(str(Path("alembic.ini"))), "head")
        yield
    finally:
        if previous is None:
            os.environ.pop("AGENTHUB_DATABASE_URL", None)
        else:
            os.environ["AGENTHUB_DATABASE_URL"] = previous


@pytest_asyncio.fixture
async def db_factory(
    migrated_database: None,
) -> async_sessionmaker[AsyncSession]:
    del migrated_database
    engine, factory = create_database(async_database_url(TEST_DATABASE_URL))
    try:
        yield factory
    finally:
        await engine.dispose()


async def _seed_revision(
    factory: async_sessionmaker[AsyncSession],
    *,
    blob_root: Path,
    revision_number: int = 1,
    stage: IngestionStage = IngestionStage.PARSING,
    status: IngestionJobStatus = IngestionJobStatus.PENDING,
    with_chunk: bool = False,
    content: str = "中文 knowledge and English retrieval",
) -> tuple[UUID, UUID, UUID]:
    async with factory() as session:
        user = User(
            email=f"{uuid4()}@m3c.test",
            normalized_email=f"{uuid4()}@m3c.test",
            password_hash="not-used",
        )
        session.add(user)
        await session.flush()
        organization = Organization(name=f"M3-C {uuid4()}", created_by=user.id)
        session.add(organization)
        await session.flush()
        workspace = Workspace(organization_id=organization.id, name=f"workspace-{uuid4()}")
        session.add(workspace)
        await session.flush()
        knowledge_base = KnowledgeBase(workspace_id=workspace.id, name="M3-C test")
        session.add(knowledge_base)
        await session.flush()
        document = Document(
            workspace_id=workspace.id,
            knowledge_base_id=knowledge_base.id,
            name="m3c.txt",
        )
        session.add(document)
        await session.flush()
        blob_key = f"m3c/{uuid4().hex}.txt"
        revision = DocumentRevision(
            workspace_id=workspace.id,
            knowledge_base_id=knowledge_base.id,
            document_id=document.id,
            revision_number=revision_number,
            original_filename="m3c.txt",
            blob_key=blob_key,
            media_type="text/plain",
            file_size=len(content.encode()),
            ingestion_status=(
                RevisionIngestionStatus.PROCESSING
                if stage == IngestionStage.INDEXING
                else RevisionIngestionStatus.PENDING
            ),
        )
        session.add(revision)
        await session.flush()
        if with_chunk:
            session.add(
                DocumentChunk(
                    chunk_id=f"m3c-{uuid4().hex}",
                    workspace_id=workspace.id,
                    knowledge_base_id=knowledge_base.id,
                    document_id=document.id,
                    document_revision_id=revision.id,
                    ordinal=0,
                    normalized_content_hash="a" * 64,
                    text="中文 knowledge and English retrieval",
                    locator={"type": "text_range", "char_start": 0, "char_end": 35},
                )
            )
        job = IngestionJob(
            workspace_id=workspace.id,
            knowledge_base_id=knowledge_base.id,
            document_revision_id=revision.id,
            status=status,
            stage=stage,
        )
        session.add(job)
        await session.commit()
    if stage == IngestionStage.PARSING:
        await LocalBlobStore(blob_root).put(
            blob_key,
            _bytes(content.encode()),
        )
    return job.id, revision.id, document.id


async def _bytes(value: bytes):
    yield value


def _settings(collection: str, blob_root: Path) -> Settings:
    return Settings(
        testing=True,
        database_url=async_database_url(TEST_DATABASE_URL),
        qdrant_url=TEST_QDRANT_URL,
        knowledge_qdrant_collection=collection,
        knowledge_dense_vector_size=16,
        blob_root=str(blob_root),
        knowledge_ingestion_enqueue_grace_seconds=0,
    )


@pytest.mark.asyncio
async def test_large_revision_replays_partial_index_writes_before_ready(
    db_factory: async_sessionmaker[AsyncSession],
    blob_root: Path,
) -> None:
    # Ten bound columns per chunk put this input just over asyncpg's
    # 32,767-argument limit when written as a single multi-VALUES statement.
    count = 3_277
    content = "".join(f"{index:015d}\n" for index in range(count))
    collection = f"agenthub_m3c_large_{uuid4().hex}"
    settings = _settings(collection, blob_root)
    settings.knowledge_chunk_overlap_chars = 0
    settings.knowledge_chunk_size_chars = 16
    job_id, revision_id, _ = await _seed_revision(db_factory, blob_root=blob_root, content=content)
    components = fake_indexing_components(settings)
    index = components.index
    first_batch: list[VectorRecord] = []
    upsert = index.upsert
    trace = RecordingTraceSink()

    def interrupt_second_write(records: Sequence[VectorRecord]) -> None:
        if first_batch:
            raise KnowledgeProviderError("QDRANT_UNAVAILABLE", "Interrupted test write.")
        upsert(records)
        first_batch.extend(records)

    client = QdrantClient(url=TEST_QDRANT_URL)
    try:
        with patch.object(index, "upsert", side_effect=interrupt_second_write):
            await _process_knowledge_ingestion(
                job_id, settings, indexing_factory=lambda _: components, trace_sink=trace
            )
        async with db_factory() as session:
            job = await session.get(IngestionJob, job_id)
            revision = await session.get(DocumentRevision, revision_id)
            chunk_count = await session.scalar(
                select(func.count())
                .select_from(DocumentChunk)
                .where(DocumentChunk.document_revision_id == revision_id)
            )
            assert chunk_count == count
            assert revision.ingestion_status == RevisionIngestionStatus.PROCESSING
            assert job.status == IngestionJobStatus.PENDING
            assert job.stage == IngestionStage.INDEXING
            assert job.last_error_code == "QDRANT_UNAVAILABLE"
            job.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        assert 0 < len(first_batch) < count
        assert client.count(collection, exact=True).count == len(first_batch)
        assert trace.ended[0][1]["point_count"] == len(first_batch)

        await _process_knowledge_ingestion(job_id, settings, indexing_factory=lambda _: components)
        async with db_factory() as session:
            job = await session.get(IngestionJob, job_id)
            revision = await session.get(DocumentRevision, revision_id)
            assert job.status == IngestionJobStatus.SUCCEEDED
            assert job.attempt_count == 2
            assert revision.ingestion_status == RevisionIngestionStatus.READY
        assert client.count(collection, exact=True).count == count
        last = f"{count - 1:015d}"
        scope = VectorScope(
            str(revision.workspace_id), str(revision.knowledge_base_id), (str(revision_id),)
        )
        hits = index.sparse_search(components.sparse.encode_query(last), scope=scope, limit=1)
        assert len(hits) == 1
        assert hits[0].payload["locator"]["char_start"] == (count - 1) * 16
        assert hits[0].payload["document_title"] == "m3c.txt"
    finally:
        index.close()
        if client.collection_exists(collection):
            client.delete_collection(collection)
        client.close()


@pytest.mark.asyncio
async def test_real_postgres_qdrant_indexing_is_ready_and_retryable(
    db_factory: async_sessionmaker[AsyncSession],
    blob_root: Path,
) -> None:
    collection = f"agenthub_m3c_{uuid4().hex}"
    settings = _settings(collection, blob_root)
    job_id, revision_id, _ = await _seed_revision(db_factory, blob_root=blob_root)
    trace = RecordingTraceSink()

    await _process_knowledge_ingestion(
        job_id,
        settings,
        indexing_factory=fake_indexing_components,
        trace_sink=trace,
    )
    async with db_factory() as session:
        revision = await session.get(DocumentRevision, revision_id)
        job = await session.get(IngestionJob, job_id)
    assert revision is not None and revision.ingestion_status == RevisionIngestionStatus.READY
    assert job is not None and job.status == IngestionJobStatus.SUCCEEDED
    assert [name for name, _ in trace.started] == ["knowledge.ingest"]
    assert [name for name, _ in trace.ended] == ["knowledge.ingest"]
    trace_projection = trace.ended[0][1]
    assert trace_projection["status"] == "succeeded"
    assert trace_projection["chunk_count"] == 1
    assert trace_projection["point_count"] == 1
    assert "中文 knowledge and English retrieval" not in str(trace_projection)
    assert str(blob_root) not in str(trace_projection)

    # A pending INDEXING job models a crash after Qdrant acknowledged the upsert
    # but before PostgreSQL READY finalization. Recompute + deterministic upsert is safe.
    retry_job, retry_revision, _ = await _seed_revision(
        db_factory,
        blob_root=blob_root,
        stage=IngestionStage.INDEXING,
        with_chunk=True,
    )
    await _process_knowledge_ingestion(
        retry_job,
        settings,
        indexing_factory=fake_indexing_components,
    )
    async with db_factory() as session:
        retry_revision_record = await session.get(DocumentRevision, retry_revision)
        retry_job_record = await session.get(IngestionJob, retry_job)
    assert retry_revision_record is not None
    assert retry_revision_record.ingestion_status == RevisionIngestionStatus.READY
    assert retry_job_record is not None
    assert retry_job_record.status == IngestionJobStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_qdrant_unavailable_keeps_indexing_retryable_then_recovers(
    db_factory: async_sessionmaker[AsyncSession],
    blob_root: Path,
) -> None:
    collection = f"agenthub_m3c_recovery_{uuid4().hex}"
    settings = _settings(collection, blob_root)
    settings.qdrant_url = "http://127.0.0.1:65530"
    settings.knowledge_qdrant_timeout_seconds = 1
    settings.knowledge_ingestion_retry_base_seconds = 1
    job_id, revision_id, _ = await _seed_revision(
        db_factory,
        blob_root=blob_root,
        stage=IngestionStage.INDEXING,
        with_chunk=True,
    )

    await _process_knowledge_ingestion(
        job_id,
        settings,
        indexing_factory=fake_indexing_components,
    )
    async with db_factory() as session:
        revision = await session.get(DocumentRevision, revision_id)
        job = await session.get(IngestionJob, job_id)
    assert revision is not None and revision.ingestion_status != RevisionIngestionStatus.READY
    assert job is not None
    assert job.status == IngestionJobStatus.PENDING
    assert job.stage == IngestionStage.INDEXING
    assert job.last_error_code == "QDRANT_UNAVAILABLE"

    settings.qdrant_url = TEST_QDRANT_URL
    # The one-second timeout above belongs to the deliberately offline endpoint.
    settings.knowledge_qdrant_timeout_seconds = Settings().knowledge_qdrant_timeout_seconds
    queue = RecordingQueue()
    async with db_factory() as session:
        await session.execute(
            update(IngestionJob)
            .where(IngestionJob.id == job_id)
            .values(
                created_at=datetime.now(UTC) - timedelta(minutes=1),
                next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )
        await session.commit()
        result = await reconcile_ingestion_jobs(session, queue=queue, settings=settings)
    assert job_id in result.requeued_job_ids
    # Reconciliation is global: a reused test DB may contain other due jobs.
    # Verify this fixture is queued once and every reported requeue was dispatched.
    assert queue.job_ids.count(job_id) == 1
    assert queue.job_ids == list(result.requeued_job_ids)

    await _process_knowledge_ingestion(
        job_id,
        settings,
        indexing_factory=fake_indexing_components,
    )
    async with db_factory() as session:
        revision = await session.get(DocumentRevision, revision_id)
        job = await session.get(IngestionJob, job_id)
    assert revision is not None and revision.ingestion_status == RevisionIngestionStatus.READY
    assert job is not None and job.status == IngestionJobStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_ingestion_trace_failure_does_not_affect_ready_transition(
    db_factory: async_sessionmaker[AsyncSession],
    blob_root: Path,
) -> None:
    settings = _settings(f"agenthub_m3c_trace_failure_{uuid4().hex}", blob_root)
    job_id, revision_id, _ = await _seed_revision(
        db_factory,
        blob_root=blob_root,
        stage=IngestionStage.INDEXING,
        with_chunk=True,
    )
    await _process_knowledge_ingestion(
        job_id,
        settings,
        indexing_factory=fake_indexing_components,
        trace_sink=FailingTraceSink(),
    )
    async with db_factory() as session:
        revision = await session.get(DocumentRevision, revision_id)
        job = await session.get(IngestionJob, job_id)
    assert revision is not None and revision.ingestion_status == RevisionIngestionStatus.READY
    assert job is not None and job.status == IngestionJobStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_taken_over_worker_cannot_finalize_ready(
    db_factory: async_sessionmaker[AsyncSession],
    blob_root: Path,
) -> None:
    job_id, revision_id, _ = await _seed_revision(
        db_factory,
        blob_root=blob_root,
        stage=IngestionStage.INDEXING,
        with_chunk=True,
    )
    async with db_factory() as session:
        old_claim = await claim_ingestion_job(session, job_id=job_id, lease_seconds=5)
    assert old_claim is not None

    async with db_factory() as session:
        await session.execute(
            update(IngestionJob)
            .where(IngestionJob.id == job_id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()
        new_claim = await claim_ingestion_job(session, job_id=job_id, lease_seconds=60)
    assert new_claim is not None and new_claim.lease_token != old_claim.lease_token

    async with db_factory() as session:
        finalized = await finalize_ingestion_ready(
            session,
            job_id=job_id,
            lease_token=old_claim.lease_token,
        )
    assert finalized is False
    async with db_factory() as session:
        revision = await session.get(DocumentRevision, revision_id)
        job = await session.get(IngestionJob, job_id)
    assert revision is not None and revision.ingestion_status != RevisionIngestionStatus.READY
    assert job is not None
    assert job.status == IngestionJobStatus.PROCESSING
    assert job.stage == IngestionStage.INDEXING
    assert job.lease_token == new_claim.lease_token


@pytest.mark.asyncio
async def test_real_qdrant_repeated_upsert_keeps_one_deterministic_point() -> None:
    collection = f"agenthub_m3c_point_{uuid4().hex}"
    index = QdrantVectorIndex(
        url=TEST_QDRANT_URL,
        collection_name=collection,
        dense_vector_size=16,
    )
    dense = DeterministicFakeDenseEmbedder(dimension=16).embed_query("same point")
    sparse = DeterministicFakeSparseEncoder().encode_query("same point")
    point_id = deterministic_point_id("m3c-real-point")
    record = VectorRecord(
        point_id=point_id,
        chunk_id="m3c-real-point",
        dense=dense,
        sparse=sparse,
        payload={
            "workspace_id": "m3c-workspace",
            "knowledge_base_id": "m3c-kb",
            "document_id": "m3c-document",
            "document_revision_id": "m3c-revision",
            "chunk_id": "m3c-real-point",
            "locator": {"type": "text_range", "char_start": 0, "char_end": 10},
        },
    )
    index.ensure_collection()
    index.upsert((record,))
    index.upsert((record,))
    hits = index.dense_search(
        dense,
        scope=VectorScope("m3c-workspace", "m3c-kb", ("m3c-revision",)),
        limit=30,
    )
    assert [hit.point_id for hit in hits] == [point_id]


@pytest.mark.asyncio
async def test_ready_revision_replacement_is_ordered_by_revision_number(
    db_factory: async_sessionmaker[AsyncSession],
    blob_root: Path,
) -> None:
    first_job, first_revision, document_id = await _seed_revision(
        db_factory,
        blob_root=blob_root,
        revision_number=1,
        stage=IngestionStage.INDEXING,
    )
    async with db_factory() as session:
        first_revision_record = await session.get(DocumentRevision, first_revision)
        assert first_revision_record is not None
        second_revision_record = DocumentRevision(
            workspace_id=first_revision_record.workspace_id,
            knowledge_base_id=first_revision_record.knowledge_base_id,
            document_id=document_id,
            revision_number=2,
            original_filename="m3c.txt",
            blob_key=f"m3c/{uuid4().hex}.txt",
            media_type="text/plain",
            file_size=1,
            ingestion_status=RevisionIngestionStatus.PROCESSING,
        )
        session.add(second_revision_record)
        await session.flush()
        second_job = IngestionJob(
            workspace_id=second_revision_record.workspace_id,
            knowledge_base_id=second_revision_record.knowledge_base_id,
            document_revision_id=second_revision_record.id,
            status=IngestionJobStatus.PENDING,
            stage=IngestionStage.INDEXING,
        )
        session.add(second_job)
        await session.commit()
        second_job_id = second_job.id

    async with db_factory() as session:
        second_claim = await claim_ingestion_job(session, job_id=second_job_id, lease_seconds=60)
    assert second_claim is not None
    async with db_factory() as session:
        assert await finalize_ingestion_ready(
            session,
            job_id=second_job_id,
            lease_token=second_claim.lease_token,
        )

    async with db_factory() as session:
        first_claim = await claim_ingestion_job(session, job_id=first_job, lease_seconds=60)
    assert first_claim is not None
    async with db_factory() as session:
        assert await finalize_ingestion_ready(
            session,
            job_id=first_job,
            lease_token=first_claim.lease_token,
        )

    async with db_factory() as session:
        first = await session.get(DocumentRevision, first_revision)
        second = await session.get(DocumentRevision, second_revision_record.id)
    assert first is not None and first.lifecycle_status == RevisionLifecycleStatus.RETIRED
    assert second is not None and second.lifecycle_status == RevisionLifecycleStatus.ACTIVE


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_at", ["dense", "cached_dense", "upsert"])
async def test_takeover_during_inflight_batch_stops_stale_worker(
    db_factory, blob_root, monkeypatch, pause_at
):
    import asyncio
    import threading

    from apps.worker.tasks import knowledge as worker

    job_id, revision_id, document_id = await _seed_revision(
        db_factory,
        blob_root=blob_root,
        stage=IngestionStage.INDEXING,
        with_chunk=True,
    )
    async with db_factory() as session:
        first = await session.scalar(
            select(DocumentChunk).where(DocumentChunk.document_revision_id == revision_id)
        )
        session.add(
            DocumentChunk(
                chunk_id=f"m3c-{uuid4().hex}",
                workspace_id=first.workspace_id,
                knowledge_base_id=first.knowledge_base_id,
                document_id=document_id,
                document_revision_id=revision_id,
                ordinal=1,
                normalized_content_hash="b" * 64,
                text="second batch",
                locator={},
            )
        )
        await session.commit()
        old = await claim_ingestion_job(session, job_id=job_id, lease_seconds=60)
    entered = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    calls = []

    def pause(name):
        calls.append(name)
        if name == pause_at.removeprefix("cached_"):
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(15)

    class Dense(DeterministicFakeDenseEmbedder):
        def document_cache_fingerprint(self):
            return "a" * 64

        def embed_documents(self, texts):
            pause("dense")
            return super().embed_documents(texts)

    class Sparse(DeterministicFakeSparseEncoder):
        def encode_documents(self, texts):
            pause("sparse")
            return super().encode_documents(texts)

    class Index:
        points = set()

        def ensure_collection(self):
            return None

        def upsert(self, records):
            pause("upsert")
            self.points.update(r.point_id for r in records)

    index = Index()
    monkeypatch.setattr(worker, "_INDEX_BATCH_SIZE", 1)
    stale_task = asyncio.create_task(
        worker._index_claim(
            db_factory,
            old,
            dense=Dense(dimension=8),
            sparse=Sparse(),
            index=index,
            cache_enabled=pause_at == "cached_dense",
            guard=worker._ClaimGuard(db_factory, old),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=15)
        async with db_factory() as session:
            await session.execute(
                update(IngestionJob)
                .where(IngestionJob.id == job_id)
                .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            await session.commit()
            owner = await claim_ingestion_job(session, job_id=job_id, lease_seconds=60)
        assert owner is not None and owner.lease_token != old.lease_token
    finally:
        resume.set()
    outcome = await stale_task
    assert outcome.stale
    assert calls == (["dense"] if pause_at != "upsert" else ["dense", "sparse", "upsert"])
    assert len(index.points) == (0 if pause_at != "upsert" else 1)
    async with db_factory() as session:
        job = await session.get(IngestionJob, job_id)
        assert job.status == "PROCESSING" and job.lease_token == owner.lease_token
        if pause_at == "cached_dense":
            assert not await session.scalar(
                select(DocumentVectorCache.text_hash).where(
                    DocumentVectorCache.workspace_id == old.workspace_id
                )
            )
    completed = await worker._index_claim(
        db_factory,
        owner,
        dense=DeterministicFakeDenseEmbedder(dimension=8),
        sparse=DeterministicFakeSparseEncoder(),
        index=index,
        cache_enabled=False,
        guard=worker._ClaimGuard(db_factory, owner),
    )
    assert not completed.stale and completed.point_count == len(index.points) == 2
    async with db_factory() as session:
        assert (await session.get(DocumentRevision, revision_id)).ingestion_status == "READY"
