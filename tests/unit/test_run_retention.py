import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.worker.celery_app import create_celery_app
from apps.worker.tasks import run_retention
from apps.worker.tasks.retention_policy import retention_days

KEY = "AGENTHUB_RUN_RETENTION_DAYS"


def test_schedule_and_worker_both_require_opt_in(monkeypatch):
    workspace = str(uuid4())
    monkeypatch.delenv(KEY, raising=False)
    assert not any(
        k.startswith("archive-run-history") for k in create_celery_app().conf.beat_schedule
    )
    monkeypatch.setenv(KEY, json.dumps({workspace: 30}))
    entry = create_celery_app().conf.beat_schedule[f"archive-run-history-{workspace}"]
    assert entry["args"] == (workspace,)
    assert entry["task"] == run_retention.archive_run_history.name
    calls = []
    monkeypatch.setattr(run_retention, "run_in_worker_runtime", calls.append)
    run_retention.archive_run_history(str(uuid4()))
    monkeypatch.delenv(KEY)
    run_retention.archive_run_history(workspace)
    assert not calls


@pytest.mark.parametrize("days", [0, -1, True, "3", 1.5, 36501])
def test_unsafe_ttl_rejected(monkeypatch, days):
    monkeypatch.setenv(KEY, json.dumps({str(uuid4()): days}))
    with pytest.raises(ValidationError):
        retention_days()
