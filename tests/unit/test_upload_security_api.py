from __future__ import annotations

import shutil
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest

from apps.api.app import create_app
from apps.api.dependencies import get_db_session
from apps.api.knowledge_dependencies import get_ingestion_queue, get_workspace_context
from apps.worker.tasks import knowledge as worker
from packages.core.config.settings import Settings
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.knowledge import composition
from packages.knowledge.adapters.office import OFFICE_MEDIA_TYPES
from packages.knowledge.adapters.sparse import BM25
from packages.knowledge.blob_store import LocalBlobStore
from packages.knowledge.chunking_policy import ChunkingPolicy, ChunkingStrategy
from packages.knowledge.ingestion import ClaimedIngestionJob
from packages.knowledge.models import Document, DocumentRevision, IngestionJob, KnowledgeBase
from packages.knowledge.parser import ProcessDocumentParser
from packages.knowledge.upload_security import validate_content_signature


class _UploadSession:
    def __init__(self, knowledge_base_id, workspace_id) -> None:
        self.knowledge_base = KnowledgeBase(
            id=knowledge_base_id,
            workspace_id=workspace_id,
            name="KB",
        )
        self.added: list[object] = []

    async def scalar(self, _statement):
        if not self.added:
            return self.knowledge_base
        if len(self.added) == 1:
            return None
        return None

    def add(self, value) -> None:
        if getattr(value, "id", None) is None:
            value.id = uuid4()
        now = datetime.now(UTC)
        for name, fallback in (
            ("created_at", now),
            ("updated_at", now),
            ("lifecycle_status", "ACTIVE"),
            ("ingestion_status", "PENDING"),
            ("status", "PENDING"),
            ("stage", "PARSING"),
            ("attempt_count", 0),
            ("last_error_code", None),
            ("safe_error_message", None),
        ):
            if getattr(value, name, None) is None:
                setattr(value, name, fallback)
        self.added.append(value)

    async def flush(self) -> None:
        for value in self.added:
            if getattr(value, "id", None) is None:
                value.id = uuid4()

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _Queue:
    def __init__(self) -> None:
        self.calls = 0

    async def enqueue(self, _job_id) -> None:
        self.calls += 1


def _context(workspace_id) -> WorkspaceExecutionContext:
    principal = PrincipalContext(request_id="upload-h1", trace_id="upload-h1", user_id=str(uuid4()))
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=principal,
            organization_id=str(uuid4()),
            org_role="OWNER",
        ),
        workspace_id=str(workspace_id),
        workspace_role="OWNER",
        permissions=frozenset({"knowledge_create"}),
    )


async def _post_upload(
    *,
    filename: str,
    content: bytes,
    media_type: str,
    oversized: bool = False,
    office_enabled: bool = False,
    revision: bool = False,
) -> tuple[httpx.Response, _UploadSession, _Queue, Path]:
    workspace_id = uuid4()
    knowledge_base_id = uuid4()
    session = _UploadSession(knowledge_base_id, workspace_id)
    queue = _Queue()
    blob_root = Path("data") / f"upload-h1-{uuid4().hex}"
    app = create_app(
        Settings(
            testing=True,
            knowledge_office_enabled=office_enabled,
            blob_root=str(blob_root),
            knowledge_max_upload_bytes=3 if oversized else 10 * 1024 * 1024,
        )
    )

    async def override_db():
        yield session

    async def override_context():
        return _context(workspace_id)

    async def override_queue():
        return queue

    app.dependency_overrides[get_db_session] = override_db
    app.dependency_overrides[get_workspace_context] = override_context
    app.dependency_overrides[get_ingestion_queue] = override_queue
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        path = f"/api/v1/workspaces/{workspace_id}/knowledge-bases/{knowledge_base_id}/documents"
        response = await client.post(
            path + (f"/{uuid4()}/revisions" if revision else ""),
            files={"file": (filename, content, media_type)},
        )
    return response, session, queue, blob_root


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [False, True])
@pytest.mark.parametrize(
    "enabled,ext,declared,content,code",
    [
        (False, ".docx", OFFICE_MEDIA_TYPES[".docx"], b"PK\x03\x04", "UNSUPPORTED_FILE"),
        (False, ".html", "text/html", b"<p>Hello</p>", "UNSUPPORTED_FILE"),
        (True, ".docx", OFFICE_MEDIA_TYPES[".xlsx"], b"PK\x03\x04", "INVALID_FILE"),
        (True, ".pptx", "application/octet-stream", b"PK\x05\x06", "INVALID_FILE"),
        (True, ".xlsx", OFFICE_MEDIA_TYPES[".xlsx"], b"text", "INVALID_FILE"),
        (True, ".html", "text/html", b"\xff", "INVALID_FILE"),
        (True, ".txt", "text/html", b"text", "INVALID_FILE"),
    ],
)
async def test_office_upload_rejection(revision, enabled, ext, declared, content, code):
    response, session, queue, root = await _post_upload(
        filename="notes" + ext,
        content=content,
        media_type=declared,
        office_enabled=enabled,
        revision=revision,
    )
    try:
        assert response.status_code == 422
        assert response.json()["error"]["code"] == code
        assert not session.added and not queue.calls and not any(root.rglob("*"))
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", [".docx", ".html", ".txt"])
async def test_upload_through_worker_to_configured_indexer(monkeypatch, extension):
    if extension == ".docx":
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            archive.writestr("word/document.xml", "<document><p><t>Hello</t></p></document>")
        content, declared = stream.getvalue(), "application/octet-stream"
    elif extension == ".html":
        content, declared = b"<p>Hello</p>", "TEXT/HTML; charset=utf-8"
    else:
        content, declared = b"Hello", "text/plain"
    response, session, queue, root = await _post_upload(
        filename="notes" + extension.upper(),
        content=content,
        media_type=declared,
        office_enabled=True,
    )
    try:
        assert response.status_code == 202, response.text
        assert queue.calls == 1
        revision = next(x for x in session.added if isinstance(x, DocumentRevision))
        job = next(x for x in session.added if isinstance(x, IngestionJob))
        assert revision.media_type == OFFICE_MEDIA_TYPES.get(extension, "text/plain")
        settings = Settings(
            testing=True,
            blob_root=str(root),
            knowledge_office_enabled=True,
            knowledge_sparse_mode="bm25",
            knowledge_bm25_b=0.4,
        )
        claim = ClaimedIngestionJob(
            id=job.id,
            workspace_id=job.workspace_id,
            knowledge_base_id=job.knowledge_base_id,
            document_revision_id=revision.id,
            document_title=revision.original_filename,
            blob_key=revision.blob_key,
            media_type=revision.media_type,
            lease_token="test",
            stage=job.stage,
            attempt_count=1,
            chunking_policy=ChunkingPolicy(
                ChunkingStrategy(revision.chunking_strategy),
                revision.chunk_size_chars,
                revision.chunk_overlap_chars,
            ),
        )
        persist = AsyncMock(return_value=True)
        index = AsyncMock(return_value=worker._IndexingOutcome(None, None, False, 1, 1))
        monkeypatch.setattr(worker, "claim_ingestion_job", AsyncMock(return_value=claim))
        monkeypatch.setattr(worker, "advance_ingestion_stage", AsyncMock(return_value=True))
        monkeypatch.setattr(worker, "persist_chunks_and_advance", persist)
        monkeypatch.setattr(worker, "_index_claim", index)
        monkeypatch.setattr(composition, "_components_cache", {})
        monkeypatch.setattr(composition, "QdrantVectorIndex", SimpleNamespace)
        await worker._process_knowledge_ingestion(job.id, settings, session_factory=AsyncMock)
        persist.assert_awaited_once()
        assert [x.text for x in persist.await_args.kwargs["chunks"]] == ["Hello"]
        index.assert_awaited_once()
        assert index.await_args.kwargs["sparse"]._bm25 == BM25(1.2, 0.4, 256)
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content", "media_type", "code"),
    [
        ("../escape.txt", b"safe", "text/plain", "PATH_TRAVERSAL"),
        ("notes.txt", b"safe", "application/pdf", "INVALID_FILE"),
        ("broken.pdf", b"not a pdf", "application/pdf", "INVALID_FILE"),
        ("report.json", b"not json", "application/json", "INVALID_FILE"),
        ("table.csv", b"%PDF-1.7", "application/pdf", "INVALID_FILE"),
    ],
)
async def test_hostile_uploads_fail_before_persistence(
    filename: str,
    content: bytes,
    media_type: str,
    code: str,
) -> None:
    response, session, queue, blob_root = await _post_upload(
        filename=filename,
        content=content,
        media_type=media_type,
    )
    try:
        assert response.status_code == 422
        assert response.json()["error"]["code"] == code
        assert session.added == []
        assert queue.calls == 0
        assert not any(blob_root.rglob("*"))
    finally:
        shutil.rmtree(blob_root, ignore_errors=True)


@pytest.mark.asyncio
async def test_oversized_upload_fails_before_revision_and_enqueue() -> None:
    response, session, queue, blob_root = await _post_upload(
        filename="large.txt",
        content=b"1234",
        media_type="text/plain",
        oversized=True,
    )
    try:
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "FILE_TOO_LARGE"
        assert session.added == []
        assert queue.calls == 0
        assert not any(blob_root.rglob("*"))
    finally:
        shutil.rmtree(blob_root, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("character", ["é", "中", "🙂"])
async def test_complete_utf8_upload_allows_a_multibyte_character_across_prefix_boundary(
    character: str,
) -> None:
    response, session, queue, blob_root = await _post_upload(
        filename="boundary.txt",
        content=b"a" * 65_535 + character.encode("utf-8"),
        media_type="text/plain",
    )
    try:
        assert response.status_code == 202, response.text
        assert queue.calls == 1
        assert sum(isinstance(item, Document) for item in session.added) == 1
        assert sum(isinstance(item, DocumentRevision) for item in session.added) == 1
        assert sum(isinstance(item, IngestionJob) for item in session.added) == 1
    finally:
        shutil.rmtree(blob_root, ignore_errors=True)


@pytest.mark.asyncio
async def test_truly_invalid_utf8_upload_is_still_rejected() -> None:
    response, session, queue, blob_root = await _post_upload(
        filename="broken.txt",
        content=b"valid-prefix-\xff-invalid",
        media_type="text/plain",
    )
    try:
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "INVALID_FILE"
        assert session.added == []
        assert queue.calls == 0
        assert not any(blob_root.rglob("*"))
    finally:
        shutil.rmtree(blob_root, ignore_errors=True)


def test_text_prefix_accepts_an_incomplete_trailing_utf8_sequence() -> None:
    content = b"a" * 65_535 + "🙂".encode()

    validate_content_signature("boundary.txt", content[:65_536])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content", "declared", "canonical", "expected"),
    [
        (
            "records.CSV",
            b"Area,Rate\r\nWest,42\r\n",
            "application/vnd.ms-excel",
            "text/csv",
            "Area: West | Rate: 42",
        ),
        (
            "records.tsv",
            b"Area\tRate\nWest\t42\n",
            "application/octet-stream",
            "text/tab-separated-values",
            "Area: West | Rate: 42",
        ),
        (
            "scan_content_list.json",
            b'[{"type":"text","page_idx":1,"text":"recognized"}]',
            "application/json",
            "application/json",
            "recognized",
        ),
    ],
)
async def test_structured_upload_dispatches_the_persisted_blob_to_its_parser(
    filename: str, content: bytes, declared: str, canonical: str, expected: str
) -> None:
    response, session, queue, blob_root = await _post_upload(
        filename=filename, content=content, media_type=declared
    )
    try:
        assert response.status_code == 202, response.text
        assert queue.calls == 1
        revision = next(item for item in session.added if isinstance(item, DocumentRevision))
        assert revision.media_type == canonical
        chunks = LocalBlobStore(blob_root).read(revision.blob_key)
        raw = b"".join([part async for part in chunks])
        assert raw == content
        parser = ProcessDocumentParser(timeout_seconds=10, max_pdf_pages=10, max_parsed_chars=100)
        result = await parser.parse(raw, media_type=revision.media_type)
        assert result.blocks[-1].text == expected
    finally:
        shutil.rmtree(blob_root, ignore_errors=True)
