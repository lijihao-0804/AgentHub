from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.worker import workspace_rls
from apps.worker.celery_app import create_celery_app
from apps.worker.tasks import run_metrics_hourly as task
from packages.core.config import settings
from packages.observability.metrics import MetricsQueryService


def test_schedule_and_service_are_opt_in(monkeypatch):
    wid = uuid4()
    disabled = settings.Settings(_env_file=None, run_metrics_hourly_workspaces=())
    assert not any(
        name.startswith("run-metrics-hourly-")
        for name in create_celery_app(disabled).conf.beat_schedule
    )
    monkeypatch.setenv("AGENTHUB_RUN_METRICS_HOURLY_WORKSPACES", f'["{wid}"]')
    monkeypatch.setattr(
        "packages.observability.metrics.get_settings", lambda: settings.Settings(_env_file=None)
    )
    enabled = settings.Settings(_env_file=None)
    app = create_celery_app(enabled)
    assert MetricsQueryService(None).hourly_workspaces == {wid}
    assert task.__name__ in app.conf.include
    job = app.conf.beat_schedule[f"run-metrics-hourly-{wid}"]
    assert job["task"] == task.refresh_run_metrics_hourly.name
    assert job["args"] == (str(wid),)
    with pytest.raises(ValidationError):
        settings.Settings(_env_file=None, run_metrics_hourly_batch_hours=0)


@pytest.mark.asyncio
async def test_allowlist_rechecked_before_worker_dispatch_and_role_lookup(monkeypatch):
    wid = uuid4()
    config = settings.Settings(_env_file=None, run_metrics_hourly_workspaces=(wid,))
    monkeypatch.setattr(task, "get_settings", lambda: config)
    monkeypatch.setattr(settings, "get_settings", lambda: config)
    dispatch = MagicMock()
    monkeypatch.setattr(task, "run_in_worker_runtime", dispatch)
    other = str(uuid4())
    task.refresh_run_metrics_hourly.run(other)
    dispatch.assert_not_called()
    name = task.refresh_run_metrics_hourly.name
    with pytest.raises(RuntimeError, match="disabled"):
        await workspace_rls._owner(None, name, dict(workspace_id=other))
    task.refresh_run_metrics_hourly.run(str(wid))
    dispatch.assert_called_once()
    control = MagicMock()
    session = AsyncMock()
    control.return_value.__aenter__.return_value = session
    result = MagicMock()
    result.scalar_one_or_none.return_value = wid
    session.execute.return_value = result
    assert await workspace_rls._owner(control, name, dict(workspace_id=str(wid))) == wid
    result.scalar_one_or_none.return_value = None
    with pytest.raises(RuntimeError, match="ownership"):
        await workspace_rls._owner(control, name, dict(workspace_id=str(wid)))
