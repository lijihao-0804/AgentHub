"""Bounded PLAT-07 backfill and reconciliation, one authorized workspace per task."""

from datetime import UTC, timedelta
from uuid import UUID

from sqlalchemy import text

from apps.worker.celery_app import celery_app
from apps.worker.runtime import run_in_worker_runtime
from packages.core.config.settings import get_settings
from packages.observability.metrics import refresh_run_metrics


async def refresh_workspace(factory, workspace: UUID, batch_hours: int) -> int:
    async with factory.begin() as session:
        now = await session.scalar(text("SELECT statement_timestamp()"))
        end = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=90)
        await session.execute(
            text("""
            DELETE FROM run_metrics_hourly
            WHERE workspace_id=:workspace AND hour_start < :start
        """),
            dict(workspace=workspace, start=start),
        )
        return await refresh_run_metrics(
            session, workspace, start=start, end=end, batch_hours=batch_hours
        )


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
