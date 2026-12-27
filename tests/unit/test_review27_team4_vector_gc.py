"""Local-only GC contracts. SQL behavior is checked separately with PostgreSQL."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.worker.tasks import vector_gc as worker
from packages.knowledge import lifecycle_inventory, vector_gc_postgres
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.point_ids import deterministic_point_id
from packages.knowledge.vector_gc import VectorIdentity, VectorPage, collect_page


def point(workspace):
    chunk = uuid4().hex * 2
    return VectorIdentity(
        str(workspace),
        str(uuid4()),
        str(uuid4()),
        str(uuid4()),
        chunk,
        deterministic_point_id(chunk),
    )


@pytest.fixture
def preview():
    ws = uuid4()
    session = AsyncMock(spec=AsyncSession)
    index = Mock(spec=QdrantVectorIndex, collection_name="preview")
    candidate, failed = point(ws), point(ws)
    events = []

    @asynccontextmanager
    async def begin():
        events.append("begin")
        yield session
        events.append("end")

    def scroll(workspace, offset):
        assert workspace == ws
        events.append("scroll")
        return VectorPage(2, (candidate, failed), 42)

    index.gc_page.side_effect = scroll
    session.execute.return_value = Mock()
    session.execute.return_value.one.return_value = (
        True,
        [candidate.point_id],
        [[failed.document_revision_id, 1, False]],
    )
    return SimpleNamespace(
        workspace=ws,
        index=index,
        session=session,
        factory=SimpleNamespace(begin=begin),
        events=events,
    )


@pytest.mark.asyncio
async def test_matching_digest_never_submits_or_locks_reference_writers(preview):
    args = preview.factory, preview.index, preview.workspace
    first = await collect_page(*args)
    assert first.status == "dry_run" and not first.apply_enabled and first.digest
    assert first.candidates == first.failed_ingestion_points == 1
    match = await collect_page(*args, approval=first.digest)
    assert match.status == "apply_disabled" and match.submitted == 0
    assert preview.events == ["scroll", "begin", "end"] * 2
    result = preview.session.execute.return_value.one
    result.return_value = (True, [], result.return_value[2])
    stale = await collect_page(*args, approval=first.digest)
    assert stale.status == "stale" and stale.digest is None
    assert stale.recovery == first.recovery
    preview.index.delete_gc_points.assert_not_called()
    sql = " ".join(str(call.args[0]) for call in preview.session.execute.await_args_list)
    assert "transaction_read_only = on" in sql and "LOCK TABLE" not in sql
    assert "statement_timeout" in sql and "lock_timeout" in sql


@pytest.mark.parametrize("table", ["agent_run_retention_archives", "wiki_compilations"])
def test_shared_history_sources_and_visibility(table):
    assert f"row_security_active('{table}')" in vector_gc_postgres._VISIBLE
    assert f"FROM {table} h WHERE h.workspace_id = :ws" in str(vector_gc_postgres._QUERY)
    assert f"FROM {table} h WHERE h.workspace_id=:ws" in str(lifecycle_inventory._REFERENCES)


@pytest.mark.asyncio
async def test_failed_revision_and_lifecycle_drift_stay_visible_in_inventory():
    ws, kb = uuid4(), uuid4()
    row = SimpleNamespace(
        id=uuid4(),
        document_id=uuid4(),
        knowledge_base_id=kb,
        revision_number=1,
        lifecycle_status="RETIRED",
        ingestion_status="FAILED",
        revoked=False,
        pending_job=True,
        job_status="FAILED",
        job_stage="INDEXING",
        successor=True,
        superseded_by_document_id=None,
        effective_date=None,
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = True
    session.scalars.return_value = [kb]

    async def revision():
        session.execute.side_effect = [[row], [], [], []]
        return (await lifecycle_inventory._collect(session, ws))["revisions"][0]

    before = await revision()
    assert before["retention"] == "protected" and not before["cleanup_allowed"]
    assert {"failed_ingestion", "index_write_unconfirmed"} <= set(before["retention_reasons"])
    row.effective_date = date(2026, 1, 2)
    dated = await revision()
    row.superseded_by_document_id = uuid4()
    replaced = await revision()
    assert len({r["document_lifecycle_hash"] for r in (before, dated, replaced)}) == 3
    assert "2026-01-02" not in json.dumps(dated)


@pytest.fixture
def task(monkeypatch, preview):
    settings = SimpleNamespace(workspace_rls_enabled=False, redis_url="redis://unused")
    workspace = str(preview.workspace)
    monkeypatch.setenv("AGENTHUB_VECTOR_GC", json.dumps({workspace: "a" * 64}))
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        worker, "production_retrieval_components", lambda _: SimpleNamespace(index=preview.index)
    )
    monkeypatch.setattr(
        worker, "run_in_worker_runtime", lambda op, settings: asyncio.run(op(preview.factory))
    )
    dispatch = Mock()
    monkeypatch.setattr(worker.gc_knowledge_vectors, "apply_async", dispatch)
    redis = MagicMock()
    monkeypatch.setattr(worker, "Redis", redis)
    claim = redis.from_url.return_value.__enter__.return_value.set
    return SimpleNamespace(
        run=worker.gc_knowledge_vectors.run,
        workspace=workspace,
        settings=settings,
        dispatch=dispatch,
        claim=claim,
    )


def test_worker_blocks_apply_and_rls_before_any_remote_access(task, preview):
    assert task.run(task.workspace, approval="a" * 64)["status"] == "apply_disabled"
    task.settings.workspace_rls_enabled = True
    assert task.run(task.workspace)["status"] == "incomplete_visibility"
    task.claim.assert_not_called()
    assert not preview.events
    task.dispatch.assert_not_called()


def test_preview_cooldown_suppresses_queued_duplicates_and_keeps_pagination(task, preview):
    keys = set()

    def claim(key, value, *, nx, ex):
        assert nx and ex == 3600
        if key in keys:
            return False
        keys.add(key)
        return True

    task.claim.side_effect = claim
    assert task.run(task.workspace)["status"] == "dry_run"
    assert task.run(task.workspace)["status"] == "cooldown"
    assert task.run(task.workspace, offset=42)["status"] == "dry_run"
    assert task.run(task.workspace, offset=42)["status"] == "cooldown"
    other = uuid4()
    assert worker._claim_preview(task.settings.redis_url, other, 42)
    assert len(keys) == 3
    assert preview.index.gc_page.call_count == 2
    task.dispatch.assert_called_once_with(
        args=(task.workspace,), kwargs={"offset": 42}, countdown=5, expires=3600
    )
    preview.index.delete_gc_points.assert_not_called()


def test_cooldown_unavailable_never_starts_a_new_chain(task, preview):
    task.claim.side_effect = RedisConnectionError()
    assert task.run(task.workspace)["status"] == "cooldown_unavailable"
    assert not preview.events
    task.dispatch.assert_not_called()


@pytest.mark.parametrize(
    "state, expected",
    [(None, "incomplete_visibility"), ("55P03", "busy"), ("57014", "scan_cancelled")],
)
def test_incomplete_scan_cannot_advance_or_issue_digest(task, preview, state, expected):
    if state is None:
        preview.session.execute.return_value.one.return_value = (False, [], [])
    else:
        error = Exception()
        error.sqlstate = state
        preview.session.execute.side_effect = [None, None, DBAPIError(None, None, error)]
    report = task.run(task.workspace, offset=7)
    assert report["status"] == expected and report["digest"] is None
    assert report["submitted"] == report["candidates"] == 0
    assert report["next_offset"] == 7
    assert preview.session.rollback.await_count == int(state is not None)
    task.dispatch.assert_not_called()
    preview.index.delete_gc_points.assert_not_called()
