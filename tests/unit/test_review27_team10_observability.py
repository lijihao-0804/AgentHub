"""Review 27. Ordinary dashboard, evidence and hourly ownership checks."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from apps.worker.tasks import run_metrics_hourly as task
from packages.agent_runtime.models import AgentRun
from packages.observability import metrics
from packages.observability.evidence import RunEvidenceService
from packages.observability.safe import _safe_attributes


@pytest.mark.asyncio
async def test_workspace_viewer_keeps_only_the_tool_timeline():
    workspace, run = uuid4(), uuid4()
    db = AsyncMock()
    db.scalar.return_value = NS(id=run, workspace_id=workspace)
    stamp = datetime.now(UTC)
    db.scalars.return_value = [
        NS(
            sequence=11,
            event_type="tool.completed",
            occurred_at=stamp,
            request_id="synthetic",
            payload={"evidence_refs": "synthetic"},
        )
    ]
    checkpoint = AsyncMock()
    result = await RunEvidenceService().tools(
        db,
        NS(workspace_id=str(workspace), permissions={"workspace_read", "evaluation_read"}),
        run,
        citation_checkpoint=checkpoint,
    )
    assert result["events"] == [
        {"sequence": 11, "type": "tool.completed", "timestamp": stamp.isoformat(), "payload": {}}
    ]
    assert result["evidence_refs"] == result["citation_refs"] == []
    assert result["content_allowed"] is False
    assert not checkpoint.mock_calls


def test_business_text_keys_are_removed_recursively_but_token_metrics_survive():
    body = {key: "synthetic" for key in ("Input", "raw_output", "answer", "query", "ResponseBody")}
    assert _safe_attributes(body | {"nested": [body], "input_tokens": 12, "output_tokens": 7}) == {
        "nested": [{}],
        "input_tokens": 12,
        "output_tokens": 7,
    }


@pytest.mark.asyncio
async def test_window_and_badges_exclude_reserved_threads_and_orphan_receipts():
    workspace, now = uuid4(), datetime.now(UTC)
    engine = create_engine("sqlite://")
    with Session(engine) as session:
        sql = session.connection().exec_driver_sql
        sql(
            "CREATE TABLE agent_runs(id, workspace_id, thread_id, started_at,"
            " status, is_evaluation)"
        )
        sql("CREATE TABLE coach_bindings(thread_id, revoked_at)")
        sql("CREATE TABLE coach_requests(thread_id)")
        sql("CREATE TABLE approvals(id, workspace_id, run_id, decision_status)")
        ids = []
        for i in range(4):
            thread, run = uuid4().hex, uuid4().hex
            ids.append(run)
            sql(
                "INSERT INTO agent_runs VALUES (?,?,?,?,?,0)",
                (run, workspace.hex, thread if i else None, now.isoformat(" "), "RUNNING"),
            )
            sql("INSERT INTO approvals VALUES (?,?,?,'PENDING')", (uuid4().hex, workspace.hex, run))
            if i in (1, 2):
                sql(
                    "INSERT INTO coach_bindings VALUES (?,?)",
                    (thread, "revoked" if i == 2 else None),
                )
            if i == 3:
                sql("INSERT INTO coach_requests VALUES (?)", (thread,))
        filters = metrics._run_filters(
            workspace, now - timedelta(days=1), now + timedelta(days=1), None
        )
        assert [key.hex for key in session.scalars(select(AgentRun.id).where(*filters))] == ids[:1]

        @asynccontextmanager
        async def factory():
            yield NS(execute=AsyncMock(side_effect=session.execute))

        service = metrics.MetricsQueryService(factory, hourly_workspaces=())
        assert await service.nav_counts(
            NS(workspace_id=str(workspace), permissions={"workspace_read"})
        ) == {"running_count": 1, "approvals_pending": 1}
    engine.dispose()


@pytest.mark.asyncio
async def test_hourly_maintenance_releases_each_hour_and_skips_busy_cleanup(monkeypatch):
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    old = [end - timedelta(days=n) for n in (92, 91)]
    recent = [end - timedelta(hours=n) for n in (1, 2)]
    sessions = []
    active = []

    @asynccontextmanager
    async def begin():
        assert not active
        db = AsyncMock()
        db.scalar.return_value = [end, False, True, None, None][len(sessions)]
        db.scalars.return_value = old
        active.append(db)
        sessions.append(db)
        yield db
        active.pop()

    monkeypatch.setattr(task, "missing_metric_hours", AsyncMock(return_value=recent))
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(task, "refresh_run_metrics", refresh)
    assert await task.refresh_workspace(NS(begin=begin), uuid4(), 2) == 2
    assert len(sessions) == 5
    for index in (1, 2):
        assert "pg_try_advisory_xact_lock" in str(sessions[index].scalar.await_args.args[0])
    sessions[1].execute.assert_not_awaited()
    assert sessions[2].execute.await_args.args[1]["hour"] == old[1]
    for idx, call in enumerate(refresh.await_args_list):
        assert call.args[0] is sessions[idx + 3]
        assert call.kwargs == {
            "start": recent[idx],
            "end": recent[idx] + timedelta(hours=1),
            "batch_hours": 1,
        }


def test_hourly_statement_boundary_and_raw_chunking():
    now = datetime.now(UTC)
    query = metrics._hourly_sql(metrics._BREAKDOWN, uuid4(), now - timedelta(hours=1), now)
    sql = query.text
    limit = metrics._DURATION_LIMIT
    assert f"cardinality(durations) BETWEEN 1 AND {limit}" in sql
    assert f"(r.n-1)/{limit}" in sql
    for table in ("coach_bindings", "coach_requests"):
        assert sql.count("NOT EXISTS (SELECT FROM " + table) == 2
    store = metrics._hour_group(store=True)
    assert f"r.n <= {limit}" in store
    assert f"count(r.id) > {limit} THEN ARRAY[]::numeric[]" in store
