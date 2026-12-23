"""Database URL handling without opening any connections."""

from unittest.mock import patch

import pytest
from sqlalchemy.engine import make_url

from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.core.workspace_rls import WorkspaceSession

WORKSPACE = "postgresql+asyncpg://agenthub_workspace:test%40%2F%25@localhost/tenant"


def test_workspace_url_preserves_credentials_and_role_enforcement():
    settings = Settings(
        _env_file=None, database_url=WORKSPACE, workspace_rls_enabled=True, process_role="api"
    )
    url = make_url(WORKSPACE)
    with (
        patch("packages.core.database.create_async_engine") as create,
        patch("packages.core.workspace_rls.enforce_database_role") as enforce,
    ):
        engine, factory = create_database(url, settings=settings, workspace_rls=True)
        assert create.call_args.args[0] is url
        assert create.call_args.kwargs["hide_parameters"] is True
        assert create.call_args.kwargs["connect_args"] == {
            "command_timeout": settings.db_command_timeout
        }
        enforce.assert_called_once_with(engine, "agenthub_workspace")
        assert factory.kw["sync_session_class"] is WorkspaceSession


def test_workspace_url_rejects_unscoped_or_different_connections():
    settings = Settings(
        _env_file=None, database_url=WORKSPACE, workspace_rls_enabled=True, process_role="api"
    )
    url = make_url(WORKSPACE)
    with patch("packages.core.database.create_async_engine") as create:
        with pytest.raises(ValueError, match="workspace factory"):
            create_database(url, settings=settings)
        for other in (
            url.set(password="different"),
            url.set(username="agenthub_worker"),
            url.set(query={"user": "agenthub_control"}),
            url.set(database="other"),
        ):
            with pytest.raises(ValueError, match="workspace factory") as exc:
                create_database(other, settings=settings, workspace_rls=True)
            assert str(exc.value) == "RLS production database requires the workspace factory"
        create.assert_not_called()


def test_sqlite_url_omits_pool_options_and_rejects_workspace_rls():
    url = make_url("sqlite+aiosqlite:///:memory:")
    with patch("packages.core.database.create_async_engine") as create:
        create_database(url)
        with pytest.raises(ValueError, match="requires PostgreSQL"):
            create_database(url, workspace_rls=True)
        create.assert_called_once_with(url, pool_pre_ping=True, hide_parameters=True)
