"""Fail-closed production composition without database/network access."""

import pytest
from pydantic import ValidationError

from packages.core.config.settings import Settings
from packages.core.database import create_database

URL = "postgresql+asyncpg://agenthub_workspace:test@localhost/tenant"
CONTROL = URL.replace("agenthub_workspace", "agenthub_control")
WORKER = URL.replace("agenthub_workspace", "agenthub_worker")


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
