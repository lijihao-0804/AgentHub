"""Process-local persistent asyncio loop and SQLAlchemy pool for Celery workers.

Celery tasks execute synchronously inside each worker child process. Running
``asyncio.run(...)`` + ``create_database(...)`` + ``engine.dispose()`` per task
tears down the event loop and PostgreSQL connection pool on every single job,
paying repeated TCP/TLS/auth handshakes and pool churn.

This module owns one persistent event loop and one persistent ``AsyncEngine`` /
``async_sessionmaker`` per worker process, initialized lazily or via Celery's
``worker_process_init`` signal and cleanly disposed on ``worker_process_shutdown``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from packages.agent_runtime.adapters.langgraph import configure_windows_asyncio_policy
from packages.core.config.settings import Settings, get_settings
from packages.core.database import create_database

_PoolConfigKey = tuple[str, int, int, float, int, float]


def _pool_config_key(settings: Settings) -> _PoolConfigKey:
    return (
        settings.database_url,
        settings.db_pool_size,
        settings.db_max_overflow,
        settings.db_pool_timeout,
        settings.db_pool_recycle,
        settings.db_command_timeout,
    )


class WorkerRuntime:
    """Owns the single persistent event loop and database pool for a worker process."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._engine: AsyncEngine | None = None
        self._session_factory: async_sessionmaker[AsyncSession] | None = None
        self._pool_key: _PoolConfigKey | None = None
        self._engine_creations = 0
        self._tasks_executed = 0

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    @property
    def engine(self) -> AsyncEngine | None:
        return self._engine

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession] | None:
        return self._session_factory

    @property
    def engine_creations(self) -> int:
        return self._engine_creations

    @property
    def tasks_executed(self) -> int:
        return self._tasks_executed

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None or self._loop.is_closed():
            configure_windows_asyncio_policy()
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        return self._loop

    async def _ensure_database_async(
        self, settings: Settings
    ) -> async_sessionmaker[AsyncSession]:
        key = _pool_config_key(settings)
        if self._engine is not None and self._session_factory is not None and self._pool_key == key:
            return self._session_factory
        if self._engine is not None:
            old_engine = self._engine
            self._engine = None
            self._session_factory = None
            self._pool_key = None
            await old_engine.dispose()
        engine, factory = create_database(settings.database_url, settings=settings)
        self._engine = engine
        self._session_factory = factory
        self._pool_key = key
        self._engine_creations += 1
        return factory

    def initialize(self, settings: Settings | None = None) -> None:
        """Eagerly create the process-local event loop and database pool."""
        app_settings = settings or get_settings()
        loop = self._ensure_loop()
        loop.run_until_complete(self._ensure_database_async(app_settings))

    def run[T](
        self,
        coro_factory: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]],
        *,
        settings: Settings | None = None,
    ) -> T:
        """Execute an async task coroutine on the persistent loop with the pooled DB."""
        app_settings = settings or get_settings()
        loop = self._ensure_loop()

        async def _runner() -> T:
            factory = await self._ensure_database_async(app_settings)
            self._tasks_executed += 1
            return await coro_factory(factory)

        return loop.run_until_complete(_runner())

    def shutdown(self) -> None:
        """Dispose the pooled AsyncEngine and close the persistent event loop."""
        loop = self._loop
        engine = self._engine
        self._engine = None
        self._session_factory = None
        self._pool_key = None
        if loop is not None and not loop.is_closed():
            try:
                if engine is not None:
                    loop.run_until_complete(engine.dispose())
                with suppress(Exception):
                    loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()
        self._loop = None


_WORKER_RUNTIME = WorkerRuntime()


def get_worker_runtime() -> WorkerRuntime:
    return _WORKER_RUNTIME


def init_worker_runtime(settings: Settings | None = None) -> None:
    _WORKER_RUNTIME.initialize(settings)


def shutdown_worker_runtime() -> None:
    _WORKER_RUNTIME.shutdown()


def run_in_worker_runtime[T](
    coro_factory: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]],
    *,
    settings: Settings | None = None,
) -> T:
    return _WORKER_RUNTIME.run(coro_factory, settings=settings)


__all__ = [
    "WorkerRuntime",
    "get_worker_runtime",
    "init_worker_runtime",
    "run_in_worker_runtime",
    "shutdown_worker_runtime",
]
