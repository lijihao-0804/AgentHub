"""Fail-closed production composition without database/network access."""

from importlib import import_module
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.core.workspace_rls import BOOTSTRAP_TABLES, PROTECTED_TABLES, set_enforcement

URL = "postgresql+asyncpg://agenthub_workspace:test@localhost/tenant"
CONTROL = URL.replace("agenthub_workspace", "agenthub_control")
WORKER = URL.replace("agenthub_workspace", "agenthub_worker")


@pytest.mark.parametrize(
    "enabled,actions", [(True, ("ENABLE", "FORCE")), (False, ("NO FORCE", "DISABLE"))]
)
def test_current_enforcement_covers_guarded_tables(enabled, actions):
    original = import_module("migrations.versions.0091_workspace_rls")
    coach = import_module("migrations.versions.0102_coach_bindings")
    requests = import_module("migrations.versions.0103_coach_requests")
    voice = import_module("migrations.versions.0105_voice_turns")
    blind = import_module("migrations.versions.0098_eval_run_blind_reviews")
    expanded = import_module("migrations.versions.0110_workspace_guards")
    assert PROTECTED_TABLES == (
        *original.TABLES,
        coach.TABLE,
        requests.TABLE,
        voice.TABLE,
        blind.TABLE,
        *expanded.EXTRA,
    )
    assert BOOTSTRAP_TABLES == expanded.BOOTSTRAP
    assert len(set(PROTECTED_TABLES)) == len(PROTECTED_TABLES)
    connection = Mock()
    set_enforcement(connection, enabled=enabled)
    assert [str(call.args[0]) for call in connection.execute.call_args_list] == [
        f"ALTER TABLE {table} {action} ROW LEVEL SECURITY"
        for table in (*PROTECTED_TABLES, *BOOTSTRAP_TABLES)
        for action in actions
    ]


def settings(**updates):
    base = dict(
        database_url=URL,
        workspace_rls_enabled=True,
        process_role="worker",
        rls_control_database_url=CONTROL,
        rls_worker_database_url=WORKER,
    )
    return Settings(_env_file=None, **(base | updates))


@pytest.mark.parametrize(
    "invalid",
    [
        {"database_url": "sqlite+aiosqlite://"},
        {"database_url": CONTROL},
        {"database_url": URL + "?user=agenthub_control"},
        {"rls_control_database_url": None},
        {"rls_worker_database_url": None},
        {"rls_worker_database_url": CONTROL},
        {"rls_control_database_url": CONTROL + "2"},
    ],
)
def test_reject_invalid_role_urls(invalid):
    with pytest.raises(ValidationError):
        settings(**invalid)


def test_no_unscoped_factory():
    config = settings(
        process_role="api", rls_control_database_url=None, rls_worker_database_url=None
    )
    with pytest.raises(ValueError, match="workspace factory"):
        create_database(URL, settings=config)
    with pytest.raises(ValueError, match="workspace factory"):
        create_database(WORKER, settings=config, workspace_rls=True)


@pytest.mark.asyncio
async def test_unknown_task_cannot_request_maintenance():
    from apps.worker.workspace_rls import _owner

    with pytest.raises(RuntimeError, match="Unclassified"):
        await _owner(None, "agenthub.reconcile_new_job", {"role": "agenthub_worker"})


def test_registered_worker_roles_match_real_celery_signatures():
    from importlib import import_module
    from inspect import signature

    from apps.worker.celery_app import celery_app
    from apps.worker.workspace_rls import _JOBS, _MAINTENANCE

    for module in celery_app.conf.include:
        import_module(module)
    tasks = {
        name: signature(task.run)
        for name, task in celery_app.tasks.items()
        if name.startswith("agenthub.")
    }
    scheduled = {
        "agenthub.archive_run_history",
        "agenthub.gc_knowledge_vectors",
        "agenthub.notify_workspace_approvals",
        "agenthub.govern_workspace_memories",
        "agenthub.refresh_run_metrics_hourly",
    }
    server_only = {"agenthub.monitor_judge_drift", "agenthub.notify_pending_approvals"}
    assert not (_MAINTENANCE & (scheduled | server_only | _JOBS.keys()))
    recovery = "agenthub.recover_summary_leases"
    assert recovery in _MAINTENANCE
    assert all(name.startswith("agenthub.reconcile_") for name in _MAINTENANCE - {recovery})
    assert set(tasks) == (
        _JOBS.keys() | scheduled | server_only | _MAINTENANCE | {"agenthub.resume_agent_run"}
    )
    for name, (_, key) in _JOBS.items():
        assert key in tasks[name].parameters
    for name in scheduled:
        tasks[name].bind(workspace_id="workspace")
    for name in server_only | _MAINTENANCE:
        assert not tasks[name].parameters
    tasks["agenthub.resume_agent_run"].bind(run_id="run", approval_id="approval")


@pytest.mark.asyncio
async def test_disabled_server_tasks_cannot_request_maintenance(monkeypatch):
    from apps.worker.tasks import judge_calibration
    from apps.worker.workspace_rls import _drift_workspaces, _owner
    from packages.core.config import settings as config

    monkeypatch.setattr(config, "get_settings", lambda: settings(approval_webhook_enabled=False))
    with pytest.raises(RuntimeError, match="disabled"):
        await _owner(None, "agenthub.notify_pending_approvals", {})
    monkeypatch.delenv(judge_calibration.ENV, raising=False)
    with pytest.raises(RuntimeError, match="disabled"):
        await _drift_workspaces(
            None, {b.workspace_id for b in judge_calibration.DriftBatch().authorized}
        )
