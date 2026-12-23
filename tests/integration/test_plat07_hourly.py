"""PLAT-07 parity tests on a migrated disposable PostgreSQL database."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from apps.worker.tasks.run_metrics_hourly import refresh_workspace
from packages.agent_runtime.models import AgentRun
from packages.core.database import create_database
from packages.observability.metrics import MetricsQueryService, refresh_run_metrics
from tests.integration import test_m6b_observability as m6b
from tests.integration.test_auxiliary_run_step_migration import _migrate
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m6a_run_observability import _add_approval, _add_run, _read_context
from tests.support.disposable_postgres import private_postgres

db_factory = m6b.db_factory
migrated_database = m6b.migrated_database
pytestmark = m6b.pytestmark

HOUR = timedelta(hours=1)


async def compare(factory, base, start, end, version=None):
    ctx = _read_context(base)
    args = dict(start=start, end=end, agent_version_id=version)
    direct = MetricsQueryService(factory, hourly_workspaces=())
    hourly = MetricsQueryService(factory, hourly_workspaces=(base["workspace_id"],))
    for method, params in [
        ("summary", args),
        ("timeseries", dict(args, bucket="hour")),
        ("timeseries", dict(args, bucket="day")),
        ("failure_analytics", args),
        ("agent_version_breakdown", dict(start=start, end=end)),
    ]:
        expected = await getattr(direct, method)(ctx, **params)
        actual = await getattr(hourly, method)(ctx, **params)
        assert actual == expected, method
    return await hourly.summary(ctx, **args)


@pytest.mark.asyncio
async def test_hourly_parity_and_invalidation(db_factory):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = now - 5 * HOUR
    async with db_factory() as session:
        base = await _seed(session, label=f"plat07-{uuid4().hex}")
        other = await _seed(session, label=f"plat07-{uuid4().hex}")
        for index, minutes in enumerate([0, 20, 61, 62, 63, 64, 65, 121, 240, 300]):
            stamp = start + timedelta(minutes=minutes)
            row = await _add_run(
                session,
                base,
                created_at=stamp,
                status="FAILED" if index == 3 else "SUCCEEDED",
                failure_code="MODEL_TIMEOUT" if index == 3 else None,
            )
            row.started_at = stamp
            row.completed_at = stamp + timedelta(microseconds=(index + 1) ** 4 * 123)
            row.total_input_tokens = 100 + index
            row.total_cached_tokens = index if index != 4 else 999
            row.model_step_count = 1 if index == 2 else 3
            row.cost_currency = "EUR" if index % 2 else "USD"
            row.cost_is_estimate = index % 3 == 0
            if index == 6:
                row.total_tokens = row.total_input_tokens = row.total_cost_amount = None
            if index == 3:
                await _add_approval(
                    session,
                    base,
                    row,
                    decision_status="APPROVED",
                    execution_status="UNKNOWN_OUTCOME",
                    created_at=stamp,
                    decided_at=stamp + timedelta(seconds=1),
                    executed_at=None,
                    failure_code="ACTION_OUTCOME_UNKNOWN",
                )
        late = await _add_run(session, base, status="WAITING_APPROVAL", created_at=start + 2 * HOUR)
        late_id = late.id
        await _add_run(session, other, status="FAILED", created_at=start + 2 * HOUR)
        await session.commit()
    wid = base["workspace_id"]

    async def refresh():
        async with db_factory.begin() as session:
            return await refresh_run_metrics(session, wid, start=start, end=now + HOUR)

    assert await refresh() == 5
    assert await refresh() == 0
    async with db_factory() as session:
        assert (
            await session.scalar(
                text("SELECT max(hour_start) FROM run_metrics_hourly WHERE workspace_id=:w"),
                dict(w=wid),
            )
        ) == now - HOUR
    result = await compare(db_factory, base, start, now + HOUR)
    assert result["usage"]["multi_round_cache_sample_count"] == 8
    assert result["latency"]["sample_count"] == 10
    assert result["approvals"]["unknown_outcome"] == 1
    await compare(db_factory, base, start + HOUR / 4, now - HOUR / 3, base["version"].id)
    await compare(db_factory, base, start, now, other["version"].id)
    await compare(db_factory, other, start, now)
    async with db_factory.begin() as session:
        late = await session.get(AgentRun, late_id)
        late.status = "SUCCEEDED"
        late.completed_at = now
        late.total_cached_tokens = 10
    result = await compare(db_factory, base, start, now)
    assert result["latency"]["sample_count"] == 10
    assert await refresh() == 1
    assert await refresh() == 0
    await compare(db_factory, base, start, now)
    async with db_factory.begin() as session:
        late = await session.get(AgentRun, late_id)
        late.started_at = start + 3 * HOUR
    assert await refresh() == 2
    async with db_factory.begin() as session:
        await session.delete(await session.get(AgentRun, late_id))
    await compare(db_factory, base, start, now)
    assert await refresh() == 1


@pytest.mark.asyncio
async def test_stale_refresh_snapshot_cannot_publish_empty_hour(db_factory):
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - HOUR
    async with db_factory() as session:
        base = await _seed(session, label=f"plat07-{uuid4().hex}")
    wid = base["workspace_id"]
    async with db_factory.begin() as worker:
        await worker.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        await worker.execute(text("SELECT 1"))
        async with db_factory.begin() as writer:
            await _add_run(writer, base, status="SUCCEEDED", created_at=start)
        with pytest.raises(RuntimeError, match="READ COMMITTED"):
            await refresh_run_metrics(worker, wid, start=start, end=end)
    assert await refresh_workspace(db_factory, wid, 1) == 1
    await compare(db_factory, base, start, end)


@pytest.mark.asyncio
async def test_batch_skips_busy_hour_then_converges(db_factory):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    async with db_factory() as session:
        base = await _seed(session, label=f"plat07-{uuid4().hex}")
    wid = base["workspace_id"]
    async with db_factory.begin() as writer:
        await _add_run(writer, base, status="SUCCEEDED", created_at=now - HOUR)
        async with db_factory.begin() as worker:
            assert await refresh_run_metrics(worker, wid, start=now - HOUR, end=now) == 0
    assert await refresh_workspace(db_factory, wid, 2) == 2
    async with db_factory.begin() as worker:
        assert await refresh_run_metrics(worker, wid, start=now - 2 * HOUR, end=now) == 0
    await compare(db_factory, base, now - 2 * HOUR, now)


@pytest.mark.asyncio
async def test_covered_hour_does_not_visit_run_rows_or_double_publish(db_factory):
    from packages.observability.metrics import _hourly_sql

    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - HOUR
    async with db_factory() as session:
        base = await _seed(session, label=f"plat07-{uuid4().hex}")
        await _add_run(session, base, status="SUCCEEDED", created_at=start)
        await session.commit()
    wid = base["workspace_id"]
    async with db_factory.begin() as worker:
        assert await refresh_run_metrics(worker, wid, start=start, end=end) == 1
        async with db_factory.begin() as duplicate:
            assert await refresh_run_metrics(duplicate, wid, start=start, end=end) == 0
    stmt = _hourly_sql("SELECT sum(runs) FROM metrics", wid, start, end)
    async with db_factory() as session:
        plan = await session.scalar(
            text("EXPLAIN (ANALYZE, FORMAT JSON) " + stmt.text),
            dict(workspace=wid, start=start, end=end),
        )
        assert await session.scalar(stmt) == 1

    def scans(node):
        if "Relation Name" in node:
            yield node["Relation Name"], node["Actual Loops"]
        for child in node.get("Plans", []):
            yield from scans(child)

    visited = {name for name, loops in scans(plan[0]["Plan"]) if loops}
    assert "run_metrics_hourly" in visited
    assert "agent_runs" not in visited


@pytest.mark.asyncio
async def test_late_writer_after_refresh_lock_invalidates_published_hour(db_factory):
    import asyncio

    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - HOUR
    async with db_factory() as session:
        base = await _seed(session, label=f"plat07-{uuid4().hex}")
        row = await _add_run(session, base, status="WAITING_APPROVAL", created_at=start)
        await session.commit()
    wid = base["workspace_id"]
    started = asyncio.Event()

    async def finish():
        async with db_factory.begin() as writer:
            started.set()
            await writer.execute(
                text("""
                UPDATE agent_runs SET status='SUCCEEDED',completed_at=now()
                WHERE workspace_id=:wid AND id=:id
            """),
                dict(wid=wid, id=row.id),
            )

    async with db_factory.begin() as worker:
        assert await refresh_run_metrics(worker, wid, start=start, end=end) == 1
        task = asyncio.create_task(finish())
        await started.wait()
    await asyncio.wait_for(task, 5)
    async with db_factory() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM run_metrics_hourly WHERE workspace_id=:wid"),
                dict(wid=wid),
            )
            == 0
        )
    summary = await compare(db_factory, base, start, end)
    assert summary["finished_runs"]["succeeded"] == 1


@pytest.fixture
def role_database():
    import os

    if os.getenv("PLAT07_DISPOSABLE_ROLE_TEST") != "1":
        pytest.skip("Transactional role fixture requires the isolated Docker database")
    # ENABLE ROW LEVEL SECURITY takes ACCESS EXCLUSIVE. A live integration
    # worker can hold a conflicting lock on the suite's shared agent_runs.
    admin = os.getenv("AGENTHUB_TEST_ADMIN_DATABASE_URL") or os.environ[
        "AGENTHUB_TEST_DATABASE_URL"
    ]
    with private_postgres(admin) as url:
        _migrate(url, "head")
        yield url


@pytest_asyncio.fixture
async def role_factory(role_database):
    engine, factory = create_database(role_database.set(drivername="postgresql+asyncpg"))
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_hourly_rls_in_disposable_database(role_factory):
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    async with role_factory() as session:
        a = await _seed(session, label=f"plat07-{uuid4().hex}")
        b = await _seed(session, label=f"plat07-{uuid4().hex}")
        # Role, grants and policy activation roll back with this transaction.
        try:
            for base in [a, b]:
                await refresh_run_metrics(session, base["workspace_id"], start=end - HOUR, end=end)
            await session.execute(text("CREATE ROLE agenthub_workspace NOLOGIN"))
            await session.execute(
                text("GRANT SELECT ON agent_runs,run_metrics_hourly TO agenthub_workspace")
            )
            await session.execute(text("ALTER TABLE agent_runs ENABLE ROW LEVEL SECURITY"))
            await session.execute(text("SET LOCAL ROLE agenthub_workspace"))
            await session.execute(
                text("SELECT set_config('app.workspace_id',:w,true)"),
                dict(w=str(a["workspace_id"])),
            )
            assert await session.scalar(text("SELECT row_security_active('agent_runs')"))
            query = text("SELECT DISTINCT workspace_id FROM run_metrics_hourly")
            assert (await session.scalars(query)).all() == [a["workspace_id"]]
            await session.execute(
                text("SELECT set_config('app.workspace_id',:w,true)"),
                dict(w=str(b["workspace_id"])),
            )
            assert (await session.scalars(query)).all() == [b["workspace_id"]]
        finally:
            await session.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("hourly", [False, True])
async def test_summary_uses_one_snapshot_across_invalidation(db_factory, hourly):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - HOUR
    async with db_factory() as session:
        base = await _seed(session, label=f"snapshot-{uuid4().hex}")
        row = await _add_run(session, base, status="WAITING_APPROVAL", created_at=start)
        wid = base["workspace_id"]
        assert await refresh_run_metrics(session, wid, start=start, end=end) == 1
        await session.commit()

    class Interleaved(AsyncSession):
        first = True

        async def execute(self, *args, **kwargs):
            result = await super().execute(*args, **kwargs)
            if self.first:
                self.first = False
                async with db_factory.begin() as writer:
                    late = await writer.get(AgentRun, row.id)
                    late.status = "SUCCEEDED"
                    late.completed_at = end
            return result

    factory = async_sessionmaker(class_=Interleaved, **db_factory.kw)
    service = MetricsQueryService(factory, hourly_workspaces=(wid,) if hourly else ())
    snapshot = await service.summary(_read_context(base), start=start, end=end)
    assert snapshot["finished_runs"]["succeeded"] == 0
    assert snapshot["current"]["waiting_approval_count"] == 1
    assert snapshot["cost"]["successful_cost_denominator"] == 0
    latest = await compare(db_factory, base, start, end)
    assert latest["cost"]["successful_cost_denominator"] == 1
    assert latest["current"]["waiting_approval_count"] == 0


@pytest.mark.asyncio
async def test_hourly_summary_shares_gap_scan_without_priced_runs(db_factory):
    from sqlalchemy import event

    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - 2 * HOUR
    async with db_factory() as session:
        base = await _seed(session, label=f"no-price-{uuid4().hex}")
        wid = base["workspace_id"]
        for stamp in (start, start + HOUR):
            row = await _add_run(session, base, status="SUCCEEDED", created_at=stamp)
            row.total_cost_amount = row.cost_currency = None
        await session.flush()
        assert await refresh_run_metrics(session, wid, start=start, end=start + HOUR) == 1
        await session.commit()
    ctx = _read_context(base)
    direct = MetricsQueryService(db_factory, hourly_workspaces=())
    hourly = MetricsQueryService(db_factory, hourly_workspaces=(wid,))
    expected = await direct.summary(ctx, start=start, end=end)
    engine = db_factory.kw["bind"].sync_engine
    queries = []

    def capture(conn, cursor, statement, parameters, context, many):
        if "run_metrics_hourly" in statement:
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        actual = await hourly.summary(ctx, start=start, end=end)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert len(queries) == 1
    assert actual == expected
    assert actual["finished_runs"]["succeeded"] == 2
    assert actual["cost"]["currencies"] == []
