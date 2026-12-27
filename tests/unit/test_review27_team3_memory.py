"""Offline memory regression checks. PostgreSQL contention is tested separately."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from apps.worker.tasks import memories as worker
from apps.worker.tasks.memory_governance import _govern_owner
from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.core.errors.exceptions import AgentHubError
from packages.memory.models import MemoryExtractionJob
from packages.memory.service import MemoryAdminService
from packages.memory.store import MAX_ACTIVE_MEMORIES_PER_OWNER, SqlAlchemyMemoryStore
from packages.model_gateway.contracts import ModelResponse
from tests.unit.test_mem08_extractor import snapshot
from tests.unit.test_mem_p1a_governance import db as db

pytestmark = pytest.mark.asyncio


@pytest.fixture
def jobs(monkeypatch):
    """Run actual claim, handoff, payload and finish SQL with one available session."""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE memory_extraction_jobs (workspace_id TEXT, agent_run_id TEXT, "
            "status TEXT, claimed_at TEXT, claim_token TEXT, provider_call_possible BOOLEAN, "
            "completed_at TEXT, failure_code TEXT, candidate_payload TEXT, "
            "updated_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(workspace_id, agent_run_id))"
        )
    state = SimpleNamespace(busy=False, overlap=False)

    @asynccontextmanager
    async def single():
        if state.busy:
            state.overlap = True
            raise AssertionError("nested session")
        state.busy = True
        try:
            with Session(engine, expire_on_commit=False) as session:

                async def scalar(statement):
                    entity = statement.column_descriptions[0]["entity"]
                    if entity is AgentRun:
                        return state.run
                    if entity is AgentVersion:
                        return state.version
                    return session.scalar(statement)

                yield SimpleNamespace(
                    scalar=scalar,
                    add=session.add,
                    scalars=AsyncMock(wraps=session.scalars),
                    get=AsyncMock(wraps=session.get),
                    execute=AsyncMock(wraps=session.execute),
                    commit=AsyncMock(wraps=session.commit),
                    rollback=AsyncMock(wraps=session.rollback),
                )
        finally:
            state.busy = False

    monkeypatch.setattr(worker, "_try_own_extraction", AsyncMock(return_value=True))
    state.factory = single
    try:
        yield state
    finally:
        engine.dispose()


async def _job(jobs):
    async with jobs.factory() as session:
        return await session.scalar(select(MemoryExtractionJob))


@pytest.mark.parametrize("mode", ["complete", "skip", "integrity", "denied", "uncertain", "late"])
async def test_review27_single_slot_extraction_and_duplicate(jobs, monkeypatch, mode):
    version = jobs.version = await snapshot()
    if mode == "integrity":
        version.resolved_spec_hash = "x" * 64
    jobs.run = SimpleNamespace(
        status="SUCCEEDED",
        input_text="Release day is Friday" if mode != "skip" else "",
        created_by=uuid4(),
        thread_id=uuid4(),
        agent_version_id=uuid4(),
    )
    context = SimpleNamespace(permissions={"agent_run"})
    monkeypatch.setattr(
        worker,
        "_authorized_memory_context",
        AsyncMock(return_value=None if mode == "denied" else context),
    )
    store = AsyncMock()
    store.select.return_value = ()
    monkeypatch.setattr(worker, "SqlAlchemyMemoryStore", lambda _: store)
    args = dict(
        workspace_id=version.workspace_id,
        run_id=uuid4(),
        request_id="offline",
        session_factory=jobs.factory,
    )
    settings = SimpleNamespace(environment="development", credential_master_key=None)
    calls = []

    async def generate(*_, before_provider_attempt):
        assert not jobs.busy
        await before_provider_attempt()
        assert not jobs.busy
        live = await _job(jobs)
        assert live.status == "RUNNING" and live.provider_call_possible is True
        calls.append(live.claim_token)
        # A simultaneous delivery must return without a second dispatch or
        # turning a live request into an uncertain terminal job.
        await worker._extract_run_memories(settings, **args)
        duplicate = await _job(jobs)
        assert duplicate.status == "RUNNING" and duplicate.claim_token == live.claim_token
        if mode == "uncertain":
            raise TimeoutError
        if mode == "late":
            await worker._reconcile_memory_jobs(
                jobs.factory, enqueue=AsyncMock(), now=datetime.now(UTC) + timedelta(minutes=10)
            )
        return ModelResponse(
            content='{"memories":[{"content":"Release day is Friday",'
            '"kind":"FACT","evidence":"Release day is Friday"}]}',
            provider="offline",
            model="offline",
        )

    gateway = AsyncMock()
    gateway.prepare_resolved.return_value = SimpleNamespace(generate_resolved=generate)
    monkeypatch.setattr(worker, "SqlAlchemyModelGateway", lambda *a, **kw: gateway)
    await worker._extract_run_memories(settings, **args)
    await worker._extract_run_memories(settings, **args)
    result = await _job(jobs)
    assert not jobs.busy and not jobs.overlap
    assert (result.status, result.failure_code) == {
        "complete": ("COMPLETED", None),
        "skip": ("SKIPPED", None),
        "integrity": ("FAILED", "AGENT_VERSION_INTEGRITY_ERROR"),
        "denied": ("SKIPPED", "AGENT_RUN_FORBIDDEN"),
        "uncertain": ("FAILED", "MEMORY_EXTRACTION_OUTCOME_UNKNOWN"),
        "late": ("FAILED", "MEMORY_EXTRACTION_OUTCOME_UNKNOWN"),
    }[mode]
    assert len(calls) == int(mode in {"complete", "uncertain", "late"})
    if mode == "complete":
        store.record.assert_awaited_once()
        assert store.record.await_args.kwargs["extraction_claim_token"] == calls[0]
    else:
        store.record.assert_not_awaited()
        assert result.candidate_payload is None
    assert result.claimed_at is None and result.completed_at is not None


async def test_review27_renewal_releases_session_and_stops_on_lost_token(jobs, monkeypatch):
    args = dict(workspace_id=uuid4(), run_id=uuid4())
    claim = await worker._claim_extraction(jobs.factory, **args)
    args["claim_token"] = claim.claim_token
    assert await worker._mark_provider_handoff(jobs.factory, **args)
    async with jobs.factory() as session:
        await session.execute(
            update(MemoryExtractionJob).values(updated_at=datetime.now(UTC) - timedelta(hours=1))
        )
        await session.commit()
    monkeypatch.setattr(worker, "_RENEW_SECONDS", 0)
    renewal = asyncio.create_task(worker._renew_provider_claim(jobs.factory, **args))
    try:
        async with asyncio.timeout(2):
            while (await _job(jobs)).updated_at < datetime.now(UTC).replace(
                tzinfo=None
            ) - timedelta(minutes=1):
                await asyncio.sleep(0)
        assert not jobs.busy
        enqueue = AsyncMock()
        fresh = await worker._reconcile_memory_jobs(jobs.factory, enqueue=enqueue)
        assert fresh["unknown"] == 0
        assert await worker._finish_extraction(jobs.factory, **args, status="COMPLETED")
        await asyncio.wait_for(renewal, 2)
        enqueue.assert_not_awaited()
    finally:
        renewal.cancel()
        await asyncio.gather(renewal, return_exceptions=True)


async def test_review27_reconcile_fences_old_claim_before_and_after_handoff(jobs):
    args = dict(workspace_id=uuid4(), run_id=uuid4())
    factory = jobs.factory
    first = await worker._claim_extraction(factory, **args)
    assert await worker._claim_extraction(factory, **args) is None
    enqueue = AsyncMock()
    now = datetime.now(UTC) + timedelta(minutes=10)
    recovered = await worker._reconcile_memory_jobs(factory, enqueue=enqueue, now=now)
    assert recovered["enqueued"] == 1
    enqueue.assert_awaited_once()
    second = await worker._claim_extraction(factory, **args)
    assert first.claim_token != second.claim_token
    assert not await worker._mark_provider_handoff(factory, **args, claim_token=first.claim_token)
    await worker._finish_extraction(factory, **args, claim_token=first.claim_token, status="FAILED")
    assert await worker._mark_provider_handoff(factory, **args, claim_token=second.claim_token)
    assert not await worker._mark_provider_handoff(factory, **args, claim_token=second.claim_token)
    unknown = await worker._reconcile_memory_jobs(factory, enqueue=enqueue, now=now)
    assert unknown["unknown"] == 1 and enqueue.await_count == 1
    assert await worker._claim_extraction(factory, **args) is None
    assert (await _job(jobs)).failure_code == "MEMORY_EXTRACTION_OUTCOME_UNKNOWN"


@pytest.mark.parametrize("busy", [False, True])
async def test_review27_idle_lock_order_and_whole_scope_deferral(busy):
    calls = []
    session = MagicMock(spec=AsyncSession)
    session.get_bind.return_value.dialect.name = "postgresql"

    async def take_partition(stmt, params):
        calls.append("partition")
        assert "pg_try_advisory_xact_lock" in str(stmt)
        assert params["key"] == f"memory-partition:{workspace}:{agent}:{owner}"
        return not busy

    async def take_rows(stmt):
        calls.append("rows")
        sql = str(stmt.compile(dialect=postgresql.dialect()))
        assert "FOR UPDATE NOWAIT" in sql and "SKIP LOCKED" not in sql
        return MagicMock(all=MagicMock(return_value=[]))

    session.scalar.side_effect = take_partition
    session.scalars.side_effect = take_rows

    @asynccontextmanager
    async def factory():
        yield session

    workspace, agent, owner = uuid4(), uuid4(), uuid4()
    assert await _govern_owner(factory, workspace, agent, owner) == 0
    assert calls == (["partition"] if busy else ["partition", "rows"])
    assert session.commit.await_count == int(not busy)


async def _restore(db, target):
    return await MemoryAdminService().reactivate(
        db.adapter, db.context, agent_id=target.agent_id, memory_id=target.id
    )


@pytest.mark.parametrize(
    "case, code",
    [
        ("expired", "MEMORY_EXPIRED"),
        ("duplicate", "MEMORY_ALREADY_ACTIVE"),
        ("replacement", "MEMORY_CONFLICT"),
        ("reverse", "MEMORY_CONFLICT"),
        ("stale", "MEMORY_ARCHIVE_CONFLICT"),
    ],
)
async def test_review27_reactivation_conflicts_leave_both_rows_untouched(db, case, code):
    original, correction = "Use UTC for release reports", "Switch to GMT for release reports"
    target = db.add(correction if case == "reverse" else original, "PREFERENCE")
    target.status = "INVALIDATED"
    if case == "expired":
        target.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    if case == "stale":
        target.created_at = datetime.now(UTC) - timedelta(days=200)
    peer = db.add(
        {"replacement": correction, "duplicate": original, "reverse": original}.get(
            case, "Window seats preferred"
        ),
        "PREFERENCE",
    )
    await db.adapter.flush()
    with pytest.raises(AgentHubError) as exc:
        await _restore(db, target)
    assert exc.value.status_code == 409 and exc.value.code == code
    assert not await SqlAlchemyMemoryStore(db.factory).reactivate(
        workspace_id=target.workspace_id, memory_id=target.id
    )
    assert (target.status, peer.status) == ("INVALIDATED", "ACTIVE")


async def test_review27_reactivation_enforces_owner_limit_and_scope(db):
    target = db.add("Use UTC for release reports", "PREFERENCE", scope_tags=["work"])
    target.status, target.salience = "INVALIDATED", 5
    peer = db.add("Switch to GMT for release reports", "PREFERENCE", scope_tags=["home"])
    peer.salience = 4
    shared = db.add(target.content, target.kind, owner=None)
    other = db.add(target.content, target.kind, owner=uuid4())
    older = [db.add(f"Test note {n}") for n in range(MAX_ACTIVE_MEMORIES_PER_OWNER - 1)]
    older[0].created_at = datetime.now(UTC) - timedelta(days=60)
    assert (await _restore(db, target)).status == "ACTIVE"
    assert older[0].provenance["archived_reason"] == "active_limit"
    assert (
        sum(r.status == "ACTIVE" for r in [*older, peer, target]) == MAX_ACTIVE_MEMORIES_PER_OWNER
    )
    db.context.permissions = {"agent_edit"}
    for unavailable in (shared, other):
        with pytest.raises(AgentHubError) as exc:
            await _restore(db, unavailable)
        assert exc.value.status_code == 404 and unavailable.status == "ACTIVE"
