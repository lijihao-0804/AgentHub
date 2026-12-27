"""Bounded PLAT-07 backfill and reconciliation, one authorized workspace per task."""

from datetime import UTC, timedelta
from uuid import UUID

from sqlalchemy import text

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from packages.core.config.settings import get_settings
from packages.observability.metrics import missing_metric_hours, refresh_run_metrics


async def refresh_workspace(factory, workspace: UUID, batch_hours: int) -> int:
    async with factory.begin() as session:
        now = await session.scalar(text("SELECT statement_timestamp()"))
        end = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=90)
        candidates = await missing_metric_hours(session, workspace, start, end, batch_hours)
        expired = list(
            await session.scalars(
                text("""
                SELECT DISTINCT hour_start FROM run_metrics_hourly
                WHERE workspace_id=:workspace AND hour_start < :start
                ORDER BY hour_start LIMIT :batch
            """),
                dict(workspace=workspace, start=start, batch=batch_hours),
            )
        )

    # Each transaction releases its lock before building or pruning another hour.
    # A busy hour is deferred to the next sweep, never waited on.
    for hour in expired:
        async with factory.begin() as session:
            locked = await session.scalar(
                text("""
                    SELECT pg_try_advisory_xact_lock(hashtext(CAST(:workspace AS text)),
                        CAST(extract(epoch FROM CAST(:hour AS timestamptz))/3600 AS integer))
                """),
                dict(workspace=str(workspace), hour=hour),
            )
            if locked:
                await session.execute(
                    text("""
                        DELETE FROM run_metrics_hourly
                        WHERE workspace_id=:workspace AND hour_start=:hour AND hour_start < :start
                    """),
                    dict(workspace=workspace, hour=hour, start=start),
                )

    refreshed = 0
    for hour in candidates:
        async with factory.begin() as session:
            refreshed += await refresh_run_metrics(
                session, workspace, start=hour, end=hour + timedelta(hours=1), batch_hours=1
            )
    return refreshed


@celery_app.task(name="agenthub.refresh_run_metrics_hourly", ignore_result=True)
def refresh_run_metrics_hourly(workspace_id: str) -> None:
    settings = get_settings()
    workspace = UUID(workspace_id)
    if workspace not in settings.run_metrics_hourly_workspaces:
        return
    run_in_worker_runtime(
        lambda factory: refresh_workspace(
            factory, workspace, settings.run_metrics_hourly_batch_hours
        ),
        settings=settings,
    )
