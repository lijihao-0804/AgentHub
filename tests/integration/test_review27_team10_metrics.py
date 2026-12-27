"""Review 27. Supplemental checks for the isolated PostgreSQL suite."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from packages.evaluation.online.service import OnlineEvaluationService
from packages.observability import metrics
from tests.integration import test_plat07_hourly as hourly

db_factory = hourly.db_factory
migrated_database = hourly.migrated_database
pytestmark = hourly.pytestmark


@pytest.mark.asyncio
async def test_oversize_group_falls_back_to_all_exact_samples(db_factory, monkeypatch):
    monkeypatch.setattr(metrics, "_DURATION_LIMIT", 2)
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=1)
    async with db_factory() as setup:
        base = await hourly._seed(setup, label=f"review27-{uuid4().hex}")
    async with db_factory.begin() as session:
        for seconds in (1, 2, 3, 4, 100):
            row = await hourly._add_run(session, base, status="SUCCEEDED", created_at=start)
            row.completed_at = row.started_at + timedelta(seconds=seconds)
    workspace = base["workspace_id"]
    async with db_factory.begin() as session:
        assert await metrics.refresh_run_metrics(session, workspace, start=start, end=end) == 1
        assert (
            await session.scalar(
                text("SELECT cardinality(durations) FROM run_metrics_hourly WHERE workspace_id=:w"),
                {"w": workspace},
            )
            == 0
        )
    summary = await hourly.compare(db_factory, base, start, end)
    assert summary["latency"]["sample_count"] == 5
    assert summary["latency"]["p50_ms"] == 3000
    assert summary["latency"]["p95_ms"] == pytest.approx(80800)


@pytest.mark.asyncio
async def test_different_runs_share_policy_without_waiting_for_previous_commit(db_factory):
    async with db_factory() as setup:
        base = await hourly._seed(setup, label=f"review27-{uuid4().hex}")
    async with db_factory.begin() as session:
        workspace = base["workspace_id"]
        policy = await OnlineEvaluationService(session).create_policy(
            workspace_id=workspace,
            created_by=base["user"].id,
            name="review27",
            sample_rate_bps=10000,
            salt="fixture",
            status="PUBLISHED",
        )
        key = dict(workspace_id=workspace, policy_id=policy.id, thread_id=str(uuid4()))
        runs = [
            await hourly._add_run(session, base, status="SUCCEEDED", created_at=datetime.now(UTC))
            for _ in range(2)
        ]
    async with db_factory.begin() as first:
        sample = await OnlineEvaluationService(first).record_sample(**key, source_run_id=runs[0].id)
        async with db_factory.begin() as second:
            await second.execute(text("SET LOCAL lock_timeout = '1s'"))
            other = await OnlineEvaluationService(second).record_sample(
                **key, source_run_id=runs[1].id
            )
            assert sample.included and other.included and sample.id != other.id
