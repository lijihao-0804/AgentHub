"""Scoped lifecycle checks using local synthetic data and no external index."""

import asyncio
import os
import subprocess
import sys
import threading
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from apps.api.routes import knowledge as routes
from apps.worker.tasks import knowledge as worker
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge import ingestion, ingestion_vectors, parser, parser_limits, services
from packages.knowledge.blob_store import LocalBlobStore
from packages.knowledge.contracts import SparseEncoding
from packages.knowledge.models import (
    Document,
    DocumentRevision,
    IngestionJob,
    KnowledgeBase,
    KnowledgeSnapshotItem,
)
from packages.knowledge.services import KnowledgeService


def context(workspace):
    return NS(
        user_id=str(uuid4()),
        request_id="local",
        workspace_id=str(workspace),
        organization=NS(organization_id=str(uuid4())),
        permissions={"knowledge_edit", "knowledge_create"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["changed", "missing", "cancelled", "revoked"])
async def test_upload_releases_both_read_phases_and_rechecks_access(tmp_path, monkeypatch, outcome):
    ws, kb = uuid4(), uuid4()
    ctx = context(ws)
    events = []
    state = NS(active=True, authorized=False)
    session = NS(
        in_transaction=lambda: state.active,
        new=[],
        dirty=[],
        deleted=[],
        in_nested_transaction=lambda: False,
        add=Mock(),
        commit=AsyncMock(),
    )

    async def rollback():
        state.active = False
        events.append("release")

    async def scalar(query):
        state.active = True
        events.append("lookup")
        if outcome == "missing" and state.authorized:
            return None
        return KnowledgeBase(id=kb, workspace_id=ws, name="local")

    session.scalar, session.rollback = scalar, rollback

    async def read(size):
        assert not state.active
        events.append("read")
        return b"sample" if events.count("read") == 1 else b""

    async def principal(request, db):
        assert db is session and not state.active
        events.append("auth")
        state.active = True
        if outcome == "cancelled":
            raise asyncio.CancelledError()
        return NS(user_id=ctx.user_id)

    async def fresh(workspace_id, actor, db):
        assert db is session and workspace_id == ws and actor.user_id == ctx.user_id
        state.authorized = True
        if outcome == "changed":
            return context(ws)
        if outcome == "revoked":
            return NS(**{**vars(ctx), "permissions": set()})
        return ctx

    monkeypatch.setattr(routes, "get_current_principal", principal)
    monkeypatch.setattr(routes, "get_workspace_context", fresh)
    queue = NS(enqueue=AsyncMock())
    request = NS(app=NS(state=NS(settings=Settings(testing=True, blob_root=str(tmp_path)))))
    upload = NS(filename="a.txt", content_type="text/plain", read=read)
    with pytest.raises(
        asyncio.CancelledError if outcome == "cancelled" else AgentHubError
    ) as caught:
        await routes.upload_document(ws, kb, request, upload, None, ctx, session, queue)
    if outcome != "cancelled":
        assert caught.value.status_code == (403 if outcome == "revoked" else 404)
    assert events[:6] == ["release", "read", "lookup", "release", "read", "auth"]
    assert not list(tmp_path.iterdir())
    session.commit.assert_not_awaited()
    session.add.assert_not_called()
    queue.enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_and_replace_preserve_first_revision_outside_io(tmp_path, monkeypatch):
    engine = create_engine("sqlite://")
    ws, kb = uuid4(), uuid4()
    for model in (KnowledgeBase, Document, DocumentRevision, IngestionJob):
        model.__table__.create(engine)
    ctx = context(ws)
    store = LocalBlobStore(tmp_path)
    monkeypatch.setattr(services, "append_audit", Mock())
    with Session(engine, expire_on_commit=False) as db:
        db.add(KnowledgeBase(id=kb, workspace_id=ws, name="local"))
        db.commit()
        session = NS(
            in_transaction=db.in_transaction,
            in_nested_transaction=db.in_nested_transaction,
            new=[],
            dirty=[],
            deleted=[],
            add=db.add,
            **{
                key: AsyncMock(wraps=getattr(db, key))
                for key in ("scalar", "rollback", "commit", "flush")
            },
        )

        async def enqueue(job_id):
            assert not db.in_transaction()
            queued.append(job_id)

        async def stream(raw):
            assert not db.in_transaction()
            yield raw
            assert not db.in_transaction()

        queued = []
        refresh = AsyncMock(return_value=ctx)
        doc_id = None
        expected = {}
        for n, raw in enumerate((b"first", b"second"), start=1):
            document, rev, job = await KnowledgeService().upload_document(
                session,
                context=ctx,
                knowledge_base_id=kb,
                filename="test.txt",
                media_type="text/plain",
                chunks=stream(raw),
                document_id=doc_id,
                blob_store=store,
                queue=NS(enqueue=enqueue),
                settings=Settings(testing=True),
                refresh_access=refresh,
            )
            assert doc_id is None or doc_id == document.id
            doc_id = document.id
            assert rev.revision_number == n and job.id == queued[-1]
            expected[rev.blob_key] = raw
        assert refresh.await_count == 2 and len(set(queued)) == 2
        assert db.query(DocumentRevision).count() == len(expected) == 2
        for key, raw in expected.items():
            assert (tmp_path / key).read_bytes() == raw
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["date", "replacement", "noop"])
async def test_pinned_lifecycle_is_read_only(change):
    engine = create_engine("sqlite://")
    ws, kb, doc, rev, snap = [uuid4() for _ in range(5)]
    scope = dict(workspace_id=ws, knowledge_base_id=kb)
    for model in (KnowledgeBase, Document, KnowledgeSnapshotItem):
        model.__table__.create(engine)
    with Session(engine, expire_on_commit=False) as db:
        document = Document(id=doc, **scope, name="v1", effective_date=date(2024, 1, 1))
        db.add_all(
            [
                KnowledgeBase(id=kb, workspace_id=ws, name="local"),
                document,
                KnowledgeSnapshotItem(
                    **scope, snapshot_id=snap, document_id=doc, document_revision_id=rev
                ),
            ]
        )
        db.commit()
        session = NS(
            scalar=AsyncMock(wraps=db.scalar), add=Mock(), commit=AsyncMock(), refresh=AsyncMock()
        )
        call = KnowledgeService().update_document_lifecycle(
            session,
            context=context(ws),
            knowledge_base_id=kb,
            document_id=doc,
            set_effective_date=change != "replacement",
            effective_date=None if change == "date" else document.effective_date,
            set_superseded_by=change == "replacement",
            superseded_by_document_id=uuid4() if change == "replacement" else None,
        )
        if change == "noop":
            assert await call is document
        else:
            with pytest.raises(AgentHubError) as err:
                await call
            assert err.value.code == "DOCUMENT_LIFECYCLE_FROZEN"
            session.commit.assert_not_awaited()
        assert (
            document.effective_date == date(2024, 1, 1)
            and document.superseded_by_document_id is None
        )
        assert db.query(KnowledgeSnapshotItem).one().document_revision_id == rev
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ([PoolTimeout(), True], True),
        ([PoolTimeout(), PoolTimeout(), True], True),
        ([PoolTimeout(), False], False),
        ([PoolTimeout()] * 3, False),
        ([False], False),
    ],
)
async def test_retry_is_bounded_and_only_renews_the_same_claim(monkeypatch, results, expected):
    factory = Mock(side_effect=lambda: nullcontext(object()))
    claim = NS(id=uuid4(), lease_token="local")
    guard = worker._ClaimGuard(factory, claim)
    renew = AsyncMock(side_effect=results)
    monkeypatch.setattr(worker, "renew_ingestion_lease", renew)
    assert await worker._renew_with_retry(guard, 60) is expected
    assert renew.await_count == len(results) == factory.call_count
    assert len({id(c.args[0]) for c in renew.await_args_list}) == len(results)
    for c in renew.await_args_list:
        assert c.kwargs == dict(job_id=claim.id, lease_token=claim.lease_token, lease_seconds=60)


@pytest.mark.asyncio
async def test_expiry_is_final_even_after_lock(monkeypatch):
    guard = worker._ClaimGuard(Mock(), NS(), started=worker.time.monotonic() - 10)
    assert not await worker._renew_with_retry(guard, 5)
    guard.factory.assert_not_called()
    end = datetime.now(UTC)
    job = NS(status="PROCESSING", lease_token="local", lease_expires_at=end)
    session = NS(scalar=AsyncMock(return_value=job), rollback=AsyncMock(), commit=AsyncMock())
    monkeypatch.setattr(ingestion, "_now", Mock(side_effect=[end - timedelta(microseconds=1), end]))
    assert not await ingestion.renew_ingestion_lease(
        session, job_id=uuid4(), lease_token="local", lease_seconds=30
    )
    session.commit.assert_not_awaited()
    session.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["bad_last", "success", "scratch_error", "lease_lost"])
async def test_first_index_validates_all_encodings_before_first_upsert(monkeypatch, case):
    scope = NS(
        workspace_id=uuid4(),
        knowledge_base_id=uuid4(),
        document_revision_id=uuid4(),
        id=uuid4(),
        lease_token="local",
        stage="EMBEDDING",
    )
    chunks = [
        NS(
            text=str(i),
            chunk_id=str(i),
            document_id=uuid4(),
            locator={},
            document_revision_id=scope.document_revision_id,
        )
        for i in range(3)
    ]
    monkeypatch.setattr(worker, "_INDEX_BATCH_SIZE", 2)
    monkeypatch.setattr(worker, "_load_chunks", AsyncMock(return_value=chunks))
    monkeypatch.setattr(worker, "advance_ingestion_stage", AsyncMock(return_value=True))
    ready = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, "finalize_ingestion_ready", ready)
    events = []
    if case == "scratch_error":
        monkeypatch.setattr(ingestion_vectors, "_write", Mock(side_effect=OSError()))

    async def check():
        if case == "lease_lost" and len(events) > 2:
            raise worker._LeaseLost()

    def encode(texts):
        events.append("encode")
        return [(float(s),) if s != "2" or case != "bad_last" else () for s in texts]

    def write(records):
        events.append([r.dense[0] for r in records])
        assert all(r.sparse == SparseEncoding((1,), (0.75,)) for r in records)

    index = NS(ensure_collection=Mock(), upsert=write)
    result = await worker._index_claim(
        lambda: nullcontext(None),
        scope,
        dense=NS(dimension=1, embed_documents=encode),
        sparse=NS(encode_documents=lambda texts: [SparseEncoding((1,), (0.75,)) for _ in texts]),
        index=index,
        guard=NS(check=check),
        cache_enabled=False,
    )
    if case == "scratch_error":
        assert result.retryable_error[0] == "INDEX_STAGING_UNAVAILABLE" and not result.point_count
        index.ensure_collection.assert_not_called()
        ready.assert_not_awaited()
    elif case == "lease_lost":
        # The in-flight write may finish. No stale second batch or READY.
        assert events == ["encode", "encode", [0.0, 1.0]]
        assert result.stale and result.point_count == 2
        ready.assert_not_awaited()
    elif case == "bad_last":
        assert events == ["encode", "encode"]
        assert result.terminal_error and result.point_count == 0
        ready.assert_not_awaited()
        index.ensure_collection.assert_not_called()
    else:
        assert events == ["encode", "encode", [0.0, 1.0], [2.0]]
        assert result.point_count == 3 and not result.stale
        ready.assert_awaited_once()


def test_plain_pdf_checks_extracted_text_before_database(monkeypatch):
    page = NS(extract_text=lambda: "sample\x00text")
    monkeypatch.setattr("pypdf.PdfReader", lambda *a, **kw: NS(pages=[page]))
    with pytest.raises(parser.DocumentParseError) as error:
        parser._parse_content(
            b"synthetic", "application/pdf", max_pdf_pages=2, max_parsed_chars=100
        )
    assert error.value.code == "PARSE_FAILED"


@pytest.mark.asyncio
async def test_async_blob_reader_opens_reads_and_closes_off_loop(monkeypatch, tmp_path):
    main = threading.get_ident()
    seen = []
    store = LocalBlobStore(tmp_path, read_chunk_size=3)

    def check(action):
        assert threading.get_ident() != main
        seen.append(action)

    def open_reader(key):
        check("open")

        def read(size):
            check("read")
            return b"abc" if len(seen) == 2 else b""

        return NS(read=read, close=lambda: check("close"))

    monkeypatch.setattr(store, "open_reader", open_reader)
    assert [part async for part in store.read("local")] == [b"abc"]
    assert seen == ["open", "read", "read", "close"]


@pytest.mark.asyncio
async def test_parser_uses_blob_handle_without_parent_read_or_copy(monkeypatch, tmp_path):
    store = LocalBlobStore(tmp_path)
    raw = b"local test"
    (tmp_path / "sample").write_bytes(raw)
    monkeypatch.setattr(store, "read", Mock(side_effect=AssertionError("materialized")))
    instance = parser.ProcessDocumentParser(
        timeout_seconds=10, max_pdf_pages=1, max_parsed_chars=50, max_input_bytes=len(raw)
    )
    result = await instance.parse_blob(store, "sample", media_type="text/plain")
    assert result.blocks[0].text == "local test"
    instance.max_input_bytes -= 1
    with pytest.raises(parser.DocumentParseError) as error:
        await instance.parse_blob(store, "sample", media_type="text/plain")
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"


def test_posix_child_limits_respect_lower_service_ceiling(monkeypatch):
    resource = NS(
        RLIMIT_CPU=1,
        RLIMIT_AS=2,
        RLIM_INFINITY=-1,
        getrlimit=Mock(side_effect=[(-1, -1), (8192, 16384)]),
        setrlimit=Mock(),
    )
    monkeypatch.setitem(sys.modules, "resource", resource)
    monkeypatch.setattr(parser_limits, "os", NS(name="posix"))
    parser_limits.limit_child(3.2)
    assert [call.args for call in resource.setrlimit.call_args_list] == [
        (1, (4, 4)),
        (2, (8192, 8192)),
    ]


def test_posix_timeout_reaps_private_process_group(monkeypatch):
    proc = NS(pid=7, wait=Mock(side_effect=[subprocess.TimeoutExpired("parser", 1), 0]))
    launch = Mock(return_value=proc)
    kill = Mock()
    monkeypatch.setattr(parser.subprocess, "Popen", launch)
    monkeypatch.setattr(parser, "os", NS(name="posix", environ={}, fspath=os.fspath, killpg=kill))
    monkeypatch.setattr(parser, "signal", NS(SIGKILL=9))
    instance = parser.ProcessDocumentParser(
        timeout_seconds=1, max_pdf_pages=1, max_parsed_chars=100
    )
    with pytest.raises(parser.DocumentParseError) as err:
        instance._parse(b"example", "text/plain")
    assert err.value.code == "PARSE_TIMEOUT"
    assert launch.call_args.kwargs["start_new_session"] is True
    kill.assert_called_once_with(proc.pid, 9)
    assert proc.wait.call_count == 2
