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
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from threading import Lock
from typing import Any

from redis import asyncio as redis_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from apps.worker.workspace_rls import WorkerRoles
from packages.agent_runtime.adapters.langgraph import configure_windows_asyncio_policy
from packages.core.config.settings import Settings, get_settings
from packages.core.database import create_database
from packages.core.http.quota import QuotaError
from packages.model_gateway.quota import WorkspaceQuotas

_PoolConfigKey = tuple[object, ...]

_task_quotas: ContextVar[WorkspaceQuotas | None] = ContextVar("worker_quotas", default=None)


def worker_quotas(settings: Settings) -> WorkspaceQuotas | None:
    quotas = _task_quotas.get()
    if quotas is None and getattr(settings, "workspace_quotas", None) is not None:
        raise QuotaError()
    return quotas


def worker_gateway_options(settings: Settings):
    quotas = worker_quotas(settings)
    return {"workspace_quota": quotas} if quotas is not None else {}


@asynccontextmanager
async def _quota_scope(settings: Settings):
    if settings.workspace_quotas is None:
        yield
        return
    # Never carry a socket across a fork or event loop. All physical attempts
    # within this job share one pool, including auxiliary model calls.
    async with redis_asyncio.from_url(settings.redis_url, decode_responses=True) as redis:
        quotas = WorkspaceQuotas(redis, settings)
        token = _task_quotas.set(quotas)
        try:
            yield
        finally:
            _task_quotas.reset(token)
            await quotas.aclose()


def _pool_config_key(settings: Settings) -> _PoolConfigKey:
    return (
        settings.database_url,
        settings.workspace_rls_enabled,
        settings.process_role,
        settings.rls_control_database_url,
        settings.rls_worker_database_url,
        settings.db_pool_size,
        settings.db_max_overflow,
        settings.db_pool_timeout,
        settings.db_pool_recycle,
        settings.db_command_timeout,
    )


class WorkerRuntime:
    """Owns the single persistent event loop and database pool for a worker process."""

    def __init__(self) -> None:
        self._owner = Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._interrupted: asyncio.Future[object] | asyncio.AbstractEventLoop | None = None
        self._engine: AsyncEngine | None = None
        self._roles: WorkerRoles | None = None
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

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        # get_running_loop only covers this thread. Take ownership *before*
        # creating a coroutine, since create_task queues it even if running
        # the loop from another thread would immediately raise.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("Worker entry point requires a synchronous caller")
        if not self._owner.acquire(blocking=False):
            raise RuntimeError("Worker runtime already in use")
        try:
            if self._loop is not None and self._loop.is_running():
                raise RuntimeError("Worker runtime already in use")
            yield
        finally:
            self._owner.release()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._interrupted is not None:
            raise RuntimeError("Worker loop interrupted. Please retire this worker process")
        if self._loop is None or self._loop.is_closed():
            configure_windows_asyncio_policy()
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        return self._loop

    async def _ensure_database_async(self, settings: Settings) -> async_sessionmaker[AsyncSession]:
        settings.validate_service_keys()
        key = _pool_config_key(settings)
        if self._engine is not None and self._session_factory is not None and self._pool_key == key:
            return self._session_factory
        if self._engine is not None:
            old_engine = self._engine
            self._engine = None
            self._session_factory = None
            self._pool_key = None
            await old_engine.dispose()
            if self._roles is not None:
                await self._roles.close()
                self._roles = None
        if settings.workspace_rls_enabled:
            roles = WorkerRoles(settings)
            engine = None
            try:
                engine, factory = create_database(
                    settings.database_url, settings=settings, workspace_rls=True
                )
                await roles.verify(factory)
            except BaseException:
                if engine is not None:
                    await engine.dispose()
                await roles.close()
                raise
            self._roles = roles
        else:
            engine, factory = create_database(settings.database_url, settings=settings)
        self._engine = engine
        self._session_factory = factory
        self._pool_key = key
        self._engine_creations += 1
        return factory

    def _run_owned[T](self, loop: asyncio.AbstractEventLoop, coro: Coroutine[Any, Any, T]) -> T:
        root = None
        try:
            root = loop.create_task(coro)
            return loop.run_until_complete(root)
        except BaseException as error:
            # Also cover Celery soft time limits and process signals raised
            # outside the coroutine. Propagate the original exception.
            if root is None:
                self._interrupted = loop
            elif not root.done() or root.cancelled() or root.exception() is not error:
                self._interrupted = root
            raise

    def initialize(self, settings: Settings | None = None) -> None:
        """Eagerly create the process-local event loop and database pool."""
        app_settings = settings or get_settings()
        with self._exclusive():
            loop = self._ensure_loop()
            self._run_owned(loop, self._ensure_database_async(app_settings))

    def run[T](
        self,
        coro_factory: Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]],
        *,
        settings: Settings | None = None,
    ) -> T:
        """Execute an async task coroutine on the persistent loop with the pooled DB."""
        app_settings = settings or get_settings()

        @_quota_scope(app_settings)
        async def _runner() -> T:
            factory = await self._ensure_database_async(app_settings)
            self._tasks_executed += 1
            if app_settings.workspace_rls_enabled:
                if self._roles is None:
                    raise RuntimeError("Missing RLS worker pools")
                return await self._roles.run(coro_factory, factory)
            return await coro_factory(factory)

        with self._exclusive():
            loop = self._ensure_loop()
            return self._run_owned(loop, _runner())

    def shutdown(self) -> None:
        """Dispose the pooled AsyncEngine and close the persistent event loop."""
        with self._exclusive():
            self._shutdown_owned()

    def _shutdown_owned(self) -> None:
        if self._interrupted is not None:
            # Even running a pool closer could advance an unconfirmed dispatch.
            # Keep ownership until process retirement. Never cancel or replay it here.
            return
        loop = self._loop
        engine = self._engine
        roles, self._roles = self._roles, None
        self._engine = None
        self._session_factory = None
        self._pool_key = None
        if loop is not None and not loop.is_closed():
            try:
                from packages.mcp.production import close_production_mcp_clients
                from packages.model_gateway.adapters.common.transport import (
                    close_provider_http_pools,
                )

                for close_pool in (close_production_mcp_clients, close_provider_http_pools):
                    with suppress(Exception):
                        loop.run_until_complete(close_pool())
                if roles is not None:
                    loop.run_until_complete(roles.close())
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
