from __future__ import annotations

import os
import time
from uuid import uuid4

import pytest
from sqlalchemy import text

from apps.worker.runtime import WorkerRuntime
from packages.agent_runtime.event_wakeup import RedisRunEventWakeup
from packages.core.config.settings import Settings

pytestmark = pytest.mark.integration

PG_URL = os.environ.get(
    "AGENTHUB_TEST_DATABASE_URL",
    "postgresql+asyncpg://agenthub:agenthub@127.0.0.1:5432/agenthub_e25_test",
)
REDIS_URL = os.environ.get("AGENTHUB_TEST_REDIS_URL", "redis://127.0.0.1:6379/0")


def test_worker_runtime_real_postgres_pool_reuse() -> None:
    runtime = WorkerRuntime()
    settings = Settings(
        testing=True,
        database_url=PG_URL,
        db_pool_size=4,
        db_max_overflow=4,
        db_pool_timeout=3.0,
        db_pool_recycle=1800,
        db_command_timeout=15.0,
    )
    try:
        pids: list[int] = []

        async def _query(factory) -> int:
            async with factory() as session:
                return int(await session.scalar(text("SELECT pg_backend_pid()")))

        for _ in range(10):
            pids.append(runtime.run(_query, settings=settings))

        assert len(pids) == 10
        assert runtime.engine_creations == 1
        # Sequential tasks on the same persistent pool reuse the exact same PG backend connection.
        assert len(set(pids)) == 1
    finally:
        runtime.shutdown()


@pytest.mark.asyncio
async def test_redis_event_wakeup_real_pubsub_and_degradation() -> None:
    run_id = uuid4()
    pub_bus = RedisRunEventWakeup(REDIS_URL)
    sub_bus = RedisRunEventWakeup(REDIS_URL)
    try:
        async with sub_bus.subscribe(run_id) as sub:
            assert sub is not None
            t0 = time.perf_counter()
            ok = await pub_bus.notify(run_id, sequence=42)
            assert ok is True
            woke = await sub.wait(timeout_seconds=2.0)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert woke is True
            assert elapsed_ms < 200.0
    finally:
        await pub_bus.aclose()
        await sub_bus.aclose()

    # Unreachable Redis degrades cleanly without raising.
    bad_bus = RedisRunEventWakeup(
        "redis://127.0.0.1:1/0",
        connect_timeout_seconds=0.2,
        publish_timeout_seconds=0.2,
    )
    assert await bad_bus.notify(run_id, sequence=1) is False
    async with bad_bus.subscribe(run_id) as sub:
        assert sub is None
    await bad_bus.aclose()
