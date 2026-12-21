from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from apps.api.app import create_app
from apps.api.knowledge_dependencies import get_agent_run_workspace_context
from apps.worker.runtime import WorkerRuntime
from packages.agent_runtime.event_wakeup import (
    RedisRunEventWakeup,
    WakeupDisconnectedError,
    run_events_channel,
)
from packages.agent_runtime.events import AgentEvent, AgentEventType
from packages.agent_runtime.runtime_service import AgentRunService
from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.core.http.admission import (
    AdmissionRejectedError,
    InProcessAdmissionController,
)


def test_create_database_dialect_compatibility(monkeypatch) -> None:
    captured: list[tuple[str, dict]] = []

    def fake_create_async_engine(url: str, **kwargs):
        captured.append((url, kwargs))
        return MagicMock()

    monkeypatch.setattr(
        "packages.core.database.create_async_engine",
        fake_create_async_engine,
    )

    settings = Settings(
        testing=True,
        database_url="postgresql+asyncpg://u:p@localhost:5432/db",
        db_pool_size=12,
        db_max_overflow=24,
        db_pool_timeout=4.5,
        db_pool_recycle=900,
        db_command_timeout=15.0,
    )
    create_database(settings.database_url, settings=settings)
    pg_url, pg_kwargs = captured[-1]
    assert pg_url == settings.database_url
    assert pg_kwargs["pool_pre_ping"] is True
    assert pg_kwargs["hide_parameters"] is True
    assert pg_kwargs["pool_size"] == 12
    assert pg_kwargs["max_overflow"] == 24
    assert pg_kwargs["pool_timeout"] == 4.5
    assert pg_kwargs["pool_recycle"] == 900
    assert pg_kwargs["connect_args"] == {"command_timeout": 15.0}

    create_database("sqlite+aiosqlite:///:memory:", settings=settings)
    sq_url, sq_kwargs = captured[-1]
    assert sq_url == "sqlite+aiosqlite:///:memory:"
    assert sq_kwargs == {"pool_pre_ping": True, "hide_parameters": True}


def test_worker_runtime_reuses_persistent_loop_and_pool(monkeypatch) -> None:
    disposed = 0

    class _FakeEngine:
        async def dispose(self) -> None:
            nonlocal disposed
            disposed += 1

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def scalar(self, _stmt):
            return 1

    def _fake_create_database(_url: str, *, settings=None):
        del settings
        return _FakeEngine(), lambda: _FakeSession()

    monkeypatch.setattr("apps.worker.runtime.create_database", _fake_create_database)

    runtime = WorkerRuntime()
    settings = Settings(testing=True, database_url="postgresql+asyncpg://u:p@localhost:5432/db")
    try:
        seen_loops: list[int] = []
        seen_factories: list[int] = []

        async def _probe(factory) -> int:
            seen_loops.append(id(asyncio.get_running_loop()))
            seen_factories.append(id(factory))
            async with factory() as session:
                return int(await session.scalar(text("SELECT 1")))

        results = [runtime.run(_probe, settings=settings) for _ in range(5)]
        assert results == [1, 1, 1, 1, 1]
        assert len(set(seen_loops)) == 1
        assert len(set(seen_factories)) == 1
        assert runtime.engine_creations == 1
        assert runtime.tasks_executed == 5
    finally:
        runtime.shutdown()
        assert disposed == 1
        assert runtime.loop is None
        assert runtime.engine is None


@pytest.mark.asyncio
async def test_admission_controller_enforces_limits_and_counters() -> None:
    controller = InProcessAdmissionController(
        max_inflight=1,
        max_queue_depth=1,
        queue_timeout_ms=60,
        retry_after_seconds=2,
    )
    lease1 = await controller.acquire()
    assert controller.snapshot().inflight == 1
    assert controller.snapshot().accepted == 1

    # Occupy the single queue slot and let it time out while testing queue_full.
    waiter_task = asyncio.create_task(controller.acquire())
    await asyncio.sleep(0.01)
    assert controller.snapshot().waiting == 1

    with pytest.raises(AdmissionRejectedError) as full_exc:
        await controller.acquire()
    assert full_exc.value.status_code == 429
    assert full_exc.value.code == "RATE_LIMITED"
    assert full_exc.value.headers == {"Retry-After": "2"}
    assert full_exc.value.reason == "queue_full"

    with pytest.raises(AdmissionRejectedError) as timeout_exc:
        await waiter_task
    assert timeout_exc.value.status_code == 429
    assert timeout_exc.value.reason == "queue_timeout"

    lease1.release()
    lease1.release()  # idempotent
    snap = controller.snapshot()
    assert snap.inflight == 0
    assert snap.waiting == 0
    assert snap.accepted == 1
    assert snap.rejected_queue_full == 1
    assert snap.rejected_timeout == 1


@pytest.mark.asyncio
async def test_api_admission_rejects_before_db_and_redis_dependencies() -> None:
    settings = Settings(
        testing=True,
        run_admission_enabled=True,
        run_admission_max_inflight=1,
        run_admission_max_queue_depth=0,
        run_admission_queue_timeout_ms=50,
        run_admission_retry_after_seconds=3,
    )
    app = create_app(settings)
    context_calls = 0

    async def _fake_context() -> WorkspaceExecutionContext:
        nonlocal context_calls
        context_calls += 1
        return WorkspaceExecutionContext(
            organization=OrganizationContext(
                principal=PrincipalContext(
                    request_id="req-1",
                    trace_id="trace-1",
                    user_id=str(uuid4()),
                ),
                organization_id=str(uuid4()),
                org_role="ADMIN",
            ),
            workspace_id=str(uuid4()),
            workspace_role="ADMIN",
            permissions=frozenset({"agent_run"}),
        )

    app.dependency_overrides[get_agent_run_workspace_context] = _fake_context

    # Saturate the single inflight slot directly so the HTTP request hits 429.
    held = await app.state.run_admission_controller.acquire()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                f"/api/v1/workspaces/{uuid4()}/agent-versions/{uuid4()}/runs",
                json={"input_text": "hello"},
            )
        assert resp.status_code == 429
        assert resp.headers.get("retry-after") == "3"
        body = resp.json()
        assert body["error"]["code"] == "RATE_LIMITED"
        # Admission ran BEFORE get_agent_run_workspace_context (0 DB / 0 Redis IO).
        assert context_calls == 0
    finally:
        held.release()


@pytest.mark.asyncio
async def test_event_wakeup_immediate_delivery_and_disconnect_fallback() -> None:
    run_id = uuid4()
    ws_id = uuid4()
    av_id = uuid4()
    assert run_events_channel(run_id) == f"agenthub:run_events:{run_id}"

    # Verify RedisRunEventWakeup silently degrades on broken client.
    class _BrokenRedis:
        async def publish(self, *_a, **_kw):
            raise ConnectionError("redis down")

        async def aclose(self):
            return None

    broken_bus = RedisRunEventWakeup(
        "redis://127.0.0.1:6379/0",
        client_factory=lambda _url: _BrokenRedis(),
    )
    assert await broken_bus.notify(run_id, sequence=1) is False

    # Fake wakeup bus: first wait wakes immediately; second wait simulates Redis drop.
    wake_event = asyncio.Event()
    wait_calls = 0

    class _FlakySubscription:
        async def wait(self, *, timeout_seconds: float) -> bool:
            nonlocal wait_calls
            wait_calls += 1
            if wait_calls == 1:
                await asyncio.wait_for(wake_event.wait(), timeout=timeout_seconds)
                return True
            raise WakeupDisconnectedError("simulated redis disconnect")

    class _FlakyBus:
        async def notify(self, _run_id: UUID, *, sequence: int | None = None) -> bool:
            del sequence
            wake_event.set()
            return True

        @asynccontextmanager
        async def subscribe(self, _run_id: UUID) -> AsyncIterator[_FlakySubscription]:
            yield _FlakySubscription()

    events_in_db: list[AgentEvent] = []
    run_stopped = False
    db_reads = 0

    class _FakeReader:
        async def read_after(self, *, after_sequence: int, **_kw) -> list[AgentEvent]:
            nonlocal db_reads
            db_reads += 1
            return [ev for ev in events_in_db if ev.sequence > after_sequence]

    service = AgentRunService(session_factory=MagicMock(), event_wakeup=_FlakyBus())
    service.event_reader = _FakeReader()

    async def _stopped(_ctx, _rid) -> bool:
        return run_stopped

    service._run_stopped_publishing = _stopped  # type: ignore[method-assign]

    ctx = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="r", trace_id="t", user_id=str(uuid4())),
            organization_id=str(uuid4()),
            org_role="ADMIN",
        ),
        workspace_id=str(ws_id),
        workspace_role="ADMIN",
        permissions=frozenset({"agent_run"}),
    )
    prepared = SimpleNamespace(id=run_id, agent_version_id=av_id)

    def _mk(seq: int, ev_type: AgentEventType) -> AgentEvent:
        return AgentEvent(
            sequence=seq,
            type=ev_type,
            request_id="r",
            run_id=str(run_id),
            agent_version_id=str(av_id),
            timestamp=datetime.now(UTC),
            payload={"status": "SUCCEEDED"} if ev_type == AgentEventType.RUN_COMPLETED else {},
        )

    received: list[int] = []
    first_delivery_ms: float | None = None

    async def _producer() -> None:
        nonlocal run_stopped
        await asyncio.sleep(0.03)
        t_pub = time.perf_counter()
        events_in_db.append(_mk(1, AgentEventType.RUN_STARTED))
        await service.event_wakeup.notify(run_id, sequence=1)  # type: ignore[union-attr]
        await asyncio.sleep(0.05)
        # Second event arrives AFTER Redis disconnects — must be delivered via fallback poll.
        events_in_db.append(_mk(2, AgentEventType.RUN_COMPLETED))
        run_stopped = True
        assert t_pub > 0

    producer_task = asyncio.create_task(_producer())
    t_start = time.perf_counter()
    async for ev in service.attach_stream(
        ctx,
        run_id=run_id,
        poll_seconds=0.05,
        wakeup_fallback_seconds=2.0,
        prepared_run=prepared,  # type: ignore[arg-type]
    ):
        received.append(ev.sequence)
        if ev.sequence == 1:
            first_delivery_ms = (time.perf_counter() - t_start) * 1000.0
    await producer_task

    assert received == [1, 2]
    assert first_delivery_ms is not None
    # Delivered well below the 2.0s fallback timeout.
    assert first_delivery_ms < 500.0
