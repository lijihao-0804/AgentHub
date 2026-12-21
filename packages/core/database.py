from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

if TYPE_CHECKING:
    from packages.core.config.settings import Settings


class Base(DeclarativeBase):
    """Base for AgentHub business tables owned by Alembic."""


def create_database(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 20,
    pool_timeout: float = 3.0,
    pool_recycle: int = 1800,
    command_timeout: float = 30.0,
    settings: Settings | None = None,
    workspace_rls: bool = False,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    if settings is not None:
        pool_size = settings.db_pool_size
        max_overflow = settings.db_max_overflow
        pool_timeout = settings.db_pool_timeout
        pool_recycle = settings.db_pool_recycle
        command_timeout = settings.db_command_timeout

    engine_kwargs: dict[str, Any] = {"pool_pre_ping": True, "hide_parameters": True}
    if database_url.startswith("sqlite"):
        # SQLite async drivers use StaticPool/NullPool and reject QueuePool
        # sizing arguments as well as asyncpg connect_args.
        pass
    else:
        engine_kwargs.update(
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_timeout=pool_timeout,
            pool_recycle=pool_recycle,
        )
        if database_url.startswith("postgresql+asyncpg://"):
            engine_kwargs["connect_args"] = {"command_timeout": command_timeout}

    if settings is not None and settings.workspace_rls_enabled:
        if not workspace_rls or database_url != settings.database_url:
            raise ValueError("RLS production database requires the workspace factory")
    if workspace_rls:
        from packages.core.workspace_rls import WorkspaceSession

        if not database_url.startswith(("postgresql+", "postgresql://")):
            raise ValueError("Workspace RLS requires PostgreSQL")
        engine = create_async_engine(database_url, **engine_kwargs)
        if settings is not None and settings.workspace_rls_enabled:
            from packages.core.workspace_rls import enforce_database_role

            enforce_database_role(engine, "agenthub_workspace")
        return engine, async_sessionmaker(
            engine, expire_on_commit=False, sync_session_class=WorkspaceSession
        )

    engine = create_async_engine(database_url, **engine_kwargs)
    return engine, async_sessionmaker(engine, expire_on_commit=False)
