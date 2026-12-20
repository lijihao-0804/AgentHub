"""Exp E52: Real PostgreSQL + Redis Before/After Backend Performance Benchmarks.

Zero external LLM calls (¥0). Measures three production backend optimizations:
  A. Worker DB connection pool + persistent event loop reuse (n=100 real PG tasks)
  B. API in-process O(1) zero-IO admission backpressure under real PG+Redis overload
  C. Cross-process SSE event stream Redis Pub/Sub wakeup vs 250ms DB polling (n=60)
     plus mid-stream Redis disconnect degradation check (zero dropped frames).
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
from redis import asyncio as redis_asyncio
from sqlalchemy import delete, text, update

from apps.api.app import create_app
from apps.api.knowledge_dependencies import get_agent_run_workspace_context
from apps.worker.runtime import WorkerRuntime
from packages.agent_runtime.event_store import RunEventReader, RunEventRecorder
from packages.agent_runtime.event_wakeup import (
    RedisRunEventWakeup,
    WakeupDisconnectedError,
)
from packages.agent_runtime.events import AgentEvent, AgentEventType
from packages.agent_runtime.models import Agent, AgentRun, AgentRunEvent, AgentVersion
from packages.agent_runtime.runtime_service import AgentRunService
from packages.control_plane.models import Organization, User, Workspace
from packages.core.config.settings import Settings
from packages.core.database import create_database
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.model_gateway.models import ModelProfile, ProviderCredential

PG_URL = os.environ.get(
    "AGENTHUB_TEST_DATABASE_URL",
    "postgresql+asyncpg://agenthub:agenthub@127.0.0.1:5432/agenthub_e25_test",
)
REDIS_URL = os.environ.get("AGENTHUB_TEST_REDIS_URL", "redis://127.0.0.1:6379/0")
OUT_JSON = Path("docs/reviews/evidence/exp-e52/backend_benchmark.json")


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def _stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "mean_ms": 0.0}
    return {
        "p50_ms": _percentile(values, 50),
        "p95_ms": _percentile(values, 95),
        "p99_ms": _percentile(values, 99),
        "mean_ms": round(statistics.mean(values), 3),
    }


def run_benchmark_a(n_tasks: int = 100) -> dict[str, Any]:
    """Benchmark A: Worker per-task asyncio.run+create_database vs WorkerRuntime."""
    # Warm up PG once before timing.
    async def _warmup() -> None:
        eng, fac = create_database(PG_URL)
        try:
            async with fac() as session:
                await session.scalar(text("SELECT 1"))
        finally:
            await eng.dispose()

    asyncio.run(_warmup())

    # BEFORE: per-task asyncio.run + create_database + engine.dispose
    before_latencies: list[float] = []
    before_pids: list[int] = []
    t0_before = time.perf_counter()
    for _ in range(n_tasks):
        t_start = time.perf_counter()

        async def _legacy_task() -> int:
            engine, factory = create_database(PG_URL)
            try:
                async with factory() as session:
                    return int(await session.scalar(text("SELECT pg_backend_pid()")))
            finally:
                await engine.dispose()

        pid = asyncio.run(_legacy_task())
        before_latencies.append((time.perf_counter() - t_start) * 1000.0)
        before_pids.append(pid)
    before_total_ms = (time.perf_counter() - t0_before) * 1000.0

    # AFTER: WorkerRuntime persistent loop + persistent connection pool
    settings = Settings(
        testing=True,
        database_url=PG_URL,
        db_pool_size=10,
        db_max_overflow=20,
        db_pool_timeout=3.0,
        db_pool_recycle=1800,
        db_command_timeout=30.0,
    )
    runtime = WorkerRuntime()
    runtime.initialize(settings)
    # One warm query on the persistent pool to establish the pooled connection.
    runtime.run(
        lambda fac: _select_pid(fac),
        settings=settings,
    )
    after_latencies: list[float] = []
    after_pids: list[int] = []
    try:
        t0_after = time.perf_counter()
        for _ in range(n_tasks):
            t_start = time.perf_counter()
            pid = runtime.run(_select_pid, settings=settings)
            after_latencies.append((time.perf_counter() - t_start) * 1000.0)
            after_pids.append(pid)
        after_total_ms = (time.perf_counter() - t0_after) * 1000.0
        engine_creations_after = runtime.engine_creations
    finally:
        runtime.shutdown()

    before_stats = _stats(before_latencies)
    after_stats = _stats(after_latencies)
    before_ops = round(n_tasks / (before_total_ms / 1000.0), 3)
    after_ops = round(n_tasks / (after_total_ms / 1000.0), 3)

    return {
        "n_tasks": n_tasks,
        "before": {
            **before_stats,
            "total_ms": round(before_total_ms, 3),
            "throughput_ops_s": before_ops,
            "engine_creations": n_tasks,
            "distinct_pg_backend_pids": len(set(before_pids)),
            "new_pg_connections_opened": n_tasks,
        },
        "after": {
            **after_stats,
            "total_ms": round(after_total_ms, 3),
            "throughput_ops_s": after_ops,
            "engine_creations": engine_creations_after,
            "distinct_pg_backend_pids": len(set(after_pids)),
            "new_pg_connections_opened": len(set(after_pids)),
        },
        "improvement": {
            "p50_reduction_pct": round(
                (1.0 - after_stats["p50_ms"] / before_stats["p50_ms"]) * 100.0, 2
            ),
            "p95_reduction_pct": round(
                (1.0 - after_stats["p95_ms"] / before_stats["p95_ms"]) * 100.0, 2
            ),
            "throughput_speedup_x": round(after_ops / before_ops, 2),
            "pg_connections_reduction_pct": round(
                (1.0 - len(set(after_pids)) / n_tasks) * 100.0, 2
            ),
        },
    }


async def _select_pid(factory) -> int:
    async with factory() as session:
        return int(await session.scalar(text("SELECT pg_backend_pid()")))


async def _run_admission_scenario(*, admission_enabled: bool) -> dict[str, Any]:
    """Run real FastAPI + real PG + real Redis overload scenario."""
    settings = Settings(
        testing=True,
        database_url=PG_URL,
        redis_url=REDIS_URL,
        db_pool_size=4,
        db_max_overflow=2,
        db_pool_timeout=3.0,
        db_pool_recycle=1800,
        db_command_timeout=15.0,
        run_admission_enabled=admission_enabled,
        run_admission_max_inflight=4,
        run_admission_max_queue_depth=4,
        run_admission_queue_timeout_ms=80,
        run_admission_retry_after_seconds=1,
    )
    app = create_app(settings)
    engine, factory = create_database(PG_URL, settings=settings)
    redis_client = redis_asyncio.from_url(REDIS_URL, decode_responses=True)
    app.state.db_engine = engine
    app.state.db_session_factory = factory
    app.state.redis = redis_client

    ws_id = uuid4()
    av_id = uuid4()
    user_id = uuid4()
    org_id = uuid4()

    db_auth_calls = 0
    redis_auth_calls = 0

    async def _real_io_context() -> WorkspaceExecutionContext:
        nonlocal db_auth_calls, redis_auth_calls
        async with factory() as session:
            # Realistic DB permission lookup holding a pooled PG connection briefly.
            await session.scalar(text("SELECT pg_sleep(0.03), 1"))
            db_auth_calls += 1
        await redis_client.ping()
        redis_auth_calls += 1
        return WorkspaceExecutionContext(
            organization=OrganizationContext(
                principal=PrincipalContext(
                    request_id=f"bench-{uuid4().hex[:8]}",
                    trace_id="bench-trace",
                    user_id=str(user_id),
                ),
                organization_id=str(org_id),
                org_role="ADMIN",
            ),
            workspace_id=str(ws_id),
            workspace_role="ADMIN",
            permissions=frozenset({"agent_run"}),
        )

    class _BenchmarkRunService:
        async def run(self, _ctx, *, agent_version_id: UUID, input_text: str):
            del agent_version_id, input_text
            async with factory() as session:
                await session.scalar(text("SELECT pg_sleep(0.06), 1"))
            return SimpleNamespace(run_id=uuid4())

        async def get_run(self, _ctx, run_id: UUID):
            now = datetime.now(UTC)
            return SimpleNamespace(
                id=run_id,
                workspace_id=ws_id,
                agent_version_id=av_id,
                status="SUCCEEDED",
                input_text="bench",
                final_output="ok",
                failure_code=None,
                model_step_count=1,
                tool_call_count=0,
                total_input_tokens=10,
                total_output_tokens=5,
                total_tokens=15,
                total_cached_tokens=0,
                total_cost_amount="0.000000",
                cost_currency="USD",
                cost_is_estimate=False,
                resolved_spec_hash="0" * 64,
                started_at=now,
                completed_at=now,
                created_at=now,
                created_by=user_id,
                thread_id=None,
                waiting_approval_id=None,
                resume_pending=False,
                event_log_complete=True,
                effective_knowledge_snapshots=[],
                effective_wiki_publications=[],
            )

    app.state.agent_run_service = _BenchmarkRunService()
    app.dependency_overrides[get_agent_run_workspace_context] = _real_io_context

    post_count = 48
    read_count = 30
    post_statuses: dict[int, int] = {}
    rejected_latencies: list[float] = []
    accepted_latencies: list[float] = []
    read_latencies: list[float] = []
    retry_after_valid = 0
    error_envelope_valid = 0
    read_ok = 0

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Warmup single ready call.
            warm = await client.get("/api/v1/ready")
            assert warm.status_code == 200

            async def _fire_post() -> None:
                nonlocal retry_after_valid, error_envelope_valid
                t0 = time.perf_counter()
                resp = await client.post(
                    f"/api/v1/workspaces/{ws_id}/agent-versions/{av_id}/runs",
                    json={"input_text": "overload probe"},
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                post_statuses[resp.status_code] = post_statuses.get(resp.status_code, 0) + 1
                if resp.status_code == 429:
                    rejected_latencies.append(elapsed_ms)
                    if resp.headers.get("retry-after") == "1":
                        retry_after_valid += 1
                    body = resp.json()
                    if body.get("error", {}).get("code") == "RATE_LIMITED":
                        error_envelope_valid += 1
                else:
                    accepted_latencies.append(elapsed_ms)

            async def _fire_readonly_probes() -> None:
                nonlocal read_ok
                # Issue co-located /api/v1/ready (real PG SELECT 1) during overload.
                await asyncio.sleep(0.015)
                for _ in range(read_count):
                    t0 = time.perf_counter()
                    resp = await client.get("/api/v1/ready")
                    read_latencies.append((time.perf_counter() - t0) * 1000.0)
                    if resp.status_code == 200:
                        read_ok += 1
                    await asyncio.sleep(0.005)

            await asyncio.gather(
                *[_fire_post() for _ in range(post_count)],
                _fire_readonly_probes(),
            )
    finally:
        await engine.dispose()
        await redis_client.aclose()

    rejected_count = post_statuses.get(429, 0)
    accepted_count = post_statuses.get(201, 0)
    controller = app.state.run_admission_controller
    snap = controller.snapshot() if controller is not None else None

    return {
        "admission_enabled": admission_enabled,
        "post_requests": post_count,
        "status_counts": {str(k): v for k, v in sorted(post_statuses.items())},
        "accepted_201": accepted_count,
        "rejected_429": rejected_count,
        "retry_after_header_valid": retry_after_valid,
        "error_envelope_rate_limited_valid": error_envelope_valid,
        "db_auth_calls_total": db_auth_calls,
        "redis_auth_calls_total": redis_auth_calls,
        "rejected_requests_db_redis_io": max(0, db_auth_calls - accepted_count),
        "rejected_latency": _stats(rejected_latencies),
        "accepted_latency": _stats(accepted_latencies),
        "colocated_ready_probe": {
            "count": read_count,
            "ok_200": read_ok,
            **_stats(read_latencies),
        },
        "controller_snapshot": (
            {
                "accepted": snap.accepted,
                "rejected_queue_full": snap.rejected_queue_full,
                "rejected_timeout": snap.rejected_timeout,
                "inflight_after": snap.inflight,
            }
            if snap is not None
            else None
        ),
    }


async def run_benchmark_b() -> dict[str, Any]:
    """Benchmark B: API admission backpressure before vs after."""
    before = await _run_admission_scenario(admission_enabled=False)
    after = await _run_admission_scenario(admission_enabled=True)
    b_p95 = before["colocated_ready_probe"]["p95_ms"]
    a_p95 = after["colocated_ready_probe"]["p95_ms"]
    b_p99 = before["colocated_ready_probe"]["p99_ms"]
    a_p99 = after["colocated_ready_probe"]["p99_ms"]
    return {
        "before": before,
        "after": after,
        "improvement": {
            "colocated_ready_p95_reduction_pct": (
                round((1.0 - a_p95 / b_p95) * 100.0, 2) if b_p95 > 0 else 0.0
            ),
            "colocated_ready_p99_reduction_pct": (
                round((1.0 - a_p99 / b_p99) * 100.0, 2) if b_p99 > 0 else 0.0
            ),
            "zero_io_on_rejected": after["rejected_requests_db_redis_io"] == 0,
        },
    }


async def _seed_run_fixture(factory) -> dict[str, UUID]:
    org_id = uuid4()
    user_id = uuid4()
    ws_id = uuid4()
    cred_id = uuid4()
    profile_id = uuid4()
    agent_id = uuid4()
    av_id = uuid4()
    run_id = uuid4()
    email = f"e52-{user_id.hex[:8]}@bench.local"
    async with factory() as session:
        session.add(
            User(
                id=user_id,
                email=email,
                normalized_email=email.lower(),
                password_hash="not-used",
                is_active=True,
            )
        )
        await session.flush()
        session.add(
            Organization(
                id=org_id,
                name=f"e52-bench-org-{org_id.hex[:8]}",
                created_by=user_id,
            )
        )
        await session.flush()
        session.add(
            Workspace(
                id=ws_id,
                organization_id=org_id,
                name=f"e52-ws-{ws_id.hex[:8]}",
            )
        )
        await session.flush()
        session.add(
            ProviderCredential(
                id=cred_id,
                workspace_id=ws_id,
                provider="openai",
                name="e52-bench-cred",
                secret_ciphertext="bench-dummy-ciphertext",
                secret_version=1,
            )
        )
        await session.flush()
        session.add(
            ModelProfile(
                id=profile_id,
                workspace_id=ws_id,
                provider_credential_id=cred_id,
                model="bench-noop",
                temperature=Decimal("0"),
                max_tokens=256,
                timeout_seconds=Decimal("10"),
            )
        )
        await session.flush()
        session.add(
            Agent(
                id=agent_id,
                workspace_id=ws_id,
                name=f"e52-agent-{agent_id.hex[:8]}",
                description="E52 SSE benchmark fixture",
                system_prompt="bench",
                model_profile_id=profile_id,
            )
        )
        await session.flush()
        session.add(
            AgentVersion(
                id=av_id,
                workspace_id=ws_id,
                agent_id=agent_id,
                version_number=1,
                spec_schema_version=1,
                resolved_spec={"schema_version": 1},
                resolved_spec_hash="0" * 64,
                created_by=user_id,
            )
        )
        await session.flush()
        session.add(
            AgentRun(
                id=run_id,
                workspace_id=ws_id,
                agent_version_id=av_id,
                status="RUNNING",
                input_text="e52 sse benchmark",
                created_by=user_id,
                resolved_spec_hash="0" * 64,
            )
        )
        await session.commit()
    return {
        "org_id": org_id,
        "user_id": user_id,
        "ws_id": ws_id,
        "cred_id": cred_id,
        "profile_id": profile_id,
        "agent_id": agent_id,
        "av_id": av_id,
        "run_id": run_id,
    }


async def _cleanup_run_fixture(factory, ids: dict[str, UUID]) -> None:
    async with factory() as session:
        await session.execute(
            delete(AgentRunEvent).where(AgentRunEvent.agent_run_id == ids["run_id"])
        )
        await session.execute(delete(AgentRun).where(AgentRun.id == ids["run_id"]))
        await session.execute(delete(AgentVersion).where(AgentVersion.id == ids["av_id"]))
        await session.execute(delete(Agent).where(Agent.id == ids["agent_id"]))
        await session.execute(delete(ModelProfile).where(ModelProfile.id == ids["profile_id"]))
        await session.execute(
            delete(ProviderCredential).where(ProviderCredential.id == ids["cred_id"])
        )
        await session.execute(delete(Workspace).where(Workspace.id == ids["ws_id"]))
        await session.execute(delete(Organization).where(Organization.id == ids["org_id"]))
        await session.execute(delete(User).where(User.id == ids["user_id"]))
        await session.commit()


async def _run_sse_trial(
    factory,
    *,
    n_events: int,
    use_redis_wakeup: bool,
    event_interval_s: float = 0.06,
) -> dict[str, Any]:
    ids = await _seed_run_fixture(factory)
    pub_bus = RedisRunEventWakeup(REDIS_URL) if use_redis_wakeup else None
    sub_bus = RedisRunEventWakeup(REDIS_URL) if use_redis_wakeup else None

    ctx = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(
                request_id="e52-sse",
                trace_id="e52-sse",
                user_id=str(ids["user_id"]),
            ),
            organization_id=str(ids["org_id"]),
            org_role="ADMIN",
        ),
        workspace_id=str(ids["ws_id"]),
        workspace_role="ADMIN",
        permissions=frozenset({"agent_run", "workspace_read"}),
    )

    select_count = 0
    real_reader = RunEventReader(factory)

    class _CountingReader:
        async def read_after(self, **kwargs):
            nonlocal select_count
            select_count += 1
            return await real_reader.read_after(**kwargs)

    service = AgentRunService(factory, event_wakeup=sub_bus)
    service.event_reader = _CountingReader()  # type: ignore[assignment]
    recorder = RunEventRecorder(
        factory,
        workspace_id=ids["ws_id"],
        run_id=ids["run_id"],
        event_wakeup=pub_bus,
    )

    commit_times: dict[int, float] = {}
    delivery_latencies_ms: list[float] = []
    received_sequences: list[int] = []

    try:
        async def _producer() -> None:
            # Give follower time to attach and subscribe.
            await asyncio.sleep(0.15)
            for seq in range(1, n_events + 1):
                ev_type = (
                    AgentEventType.RUN_COMPLETED
                    if seq == n_events
                    else AgentEventType.MESSAGE_STARTED
                )
                payload = (
                    {"status": "SUCCEEDED", "output": "done"}
                    if seq == n_events
                    else {"model_round": seq}
                )
                ev = AgentEvent(
                    sequence=seq,
                    type=ev_type,
                    request_id="e52-sse",
                    run_id=str(ids["run_id"]),
                    agent_version_id=str(ids["av_id"]),
                    timestamp=datetime.now(UTC),
                    payload=payload,
                )
                await recorder.arecord(ev)
                commit_times[seq] = time.perf_counter()
                if seq < n_events:
                    await asyncio.sleep(event_interval_s)

            async with factory() as session:
                await session.execute(
                    update(AgentRun)
                    .where(AgentRun.id == ids["run_id"])
                    .values(status="SUCCEEDED", completed_at=datetime.now(UTC))
                )
                await session.commit()
            if pub_bus is not None:
                await pub_bus.notify(ids["run_id"], sequence=n_events)

        producer_task = asyncio.create_task(_producer())
        async for event in service.attach_stream(
            ctx,
            run_id=ids["run_id"],
            poll_seconds=0.25,
            wakeup_fallback_seconds=2.0,
        ):
            now = time.perf_counter()
            received_sequences.append(event.sequence)
            if event.sequence in commit_times:
                latency_ms = max(0.0, (now - commit_times[event.sequence]) * 1000.0)
                delivery_latencies_ms.append(latency_ms)
        await producer_task
    finally:
        if pub_bus is not None:
            await pub_bus.aclose()
        if sub_bus is not None:
            await sub_bus.aclose()
        await _cleanup_run_fixture(factory, ids)

    return {
        "n_events": n_events,
        "received_count": len(received_sequences),
        "exact_sequence_match": received_sequences == list(range(1, n_events + 1)),
        "db_select_polls": select_count,
        **_stats(delivery_latencies_ms),
    }


async def _run_sse_disconnect_degradation_check(factory, n_events: int = 10) -> dict[str, Any]:
    """Verify zero dropped frames when Redis drops mid-stream on real PG."""
    ids = await _seed_run_fixture(factory)
    pub_bus = RedisRunEventWakeup(REDIS_URL)
    real_sub_bus = RedisRunEventWakeup(REDIS_URL)

    class _DisconnectAfterHalfBus:
        def __init__(self) -> None:
            self.waits = 0

        async def notify(self, run_id: UUID, *, sequence: int | None = None) -> bool:
            return await pub_bus.notify(run_id, sequence=sequence)

        def subscribe(self, run_id: UUID):
            outer = self

            class _Ctx:
                def __init__(self) -> None:
                    self._inner = real_sub_bus.subscribe(run_id)
                    self._sub = None

                async def __aenter__(self):
                    self._sub = await self._inner.__aenter__()
                    return self

                async def __aexit__(self, *exc):
                    return await self._inner.__aexit__(*exc)

                async def wait(self, *, timeout_seconds: float) -> bool:
                    outer.waits += 1
                    if outer.waits > n_events // 2:
                        raise WakeupDisconnectedError("simulated mid-stream redis disconnect")
                    assert self._sub is not None
                    return await self._sub.wait(timeout_seconds=timeout_seconds)

            return _Ctx()

    ctx = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(
                request_id="e52-deg",
                trace_id="e52-deg",
                user_id=str(ids["user_id"]),
            ),
            organization_id=str(ids["org_id"]),
            org_role="ADMIN",
        ),
        workspace_id=str(ids["ws_id"]),
        workspace_role="ADMIN",
        permissions=frozenset({"agent_run", "workspace_read"}),
    )

    service = AgentRunService(factory, event_wakeup=_DisconnectAfterHalfBus())
    recorder = RunEventRecorder(
        factory,
        workspace_id=ids["ws_id"],
        run_id=ids["run_id"],
        event_wakeup=pub_bus,
    )
    received: list[int] = []
    try:
        async def _producer() -> None:
            await asyncio.sleep(0.1)
            for seq in range(1, n_events + 1):
                ev = AgentEvent(
                    sequence=seq,
                    type=(
                        AgentEventType.RUN_COMPLETED
                        if seq == n_events
                        else AgentEventType.MESSAGE_STARTED
                    ),
                    request_id="e52-deg",
                    run_id=str(ids["run_id"]),
                    agent_version_id=str(ids["av_id"]),
                    timestamp=datetime.now(UTC),
                    payload=(
                        {"status": "SUCCEEDED"} if seq == n_events else {"model_round": seq}
                    ),
                )
                await recorder.arecord(ev)
                await asyncio.sleep(0.03)
            async with factory() as session:
                await session.execute(
                    update(AgentRun)
                    .where(AgentRun.id == ids["run_id"])
                    .values(status="SUCCEEDED", completed_at=datetime.now(UTC))
                )
                await session.commit()
            await pub_bus.notify(ids["run_id"], sequence=n_events)

        task = asyncio.create_task(_producer())
        async for ev in service.attach_stream(
            ctx,
            run_id=ids["run_id"],
            poll_seconds=0.05,
            wakeup_fallback_seconds=2.0,
        ):
            received.append(ev.sequence)
        await task
    finally:
        await pub_bus.aclose()
        await real_sub_bus.aclose()
        await _cleanup_run_fixture(factory, ids)

    return {
        "n_events": n_events,
        "received_count": len(received),
        "exact_sequence_match": received == list(range(1, n_events + 1)),
        "zero_dropped_frames": len(received) == n_events,
    }


async def run_benchmark_c(n_events: int = 60) -> dict[str, Any]:
    """Benchmark C: Cross-process SSE Redis Pub/Sub wakeup vs 250ms DB polling."""
    engine, factory = create_database(PG_URL)
    try:
        before = await _run_sse_trial(
            factory, n_events=n_events, use_redis_wakeup=False, event_interval_s=0.06
        )
        after = await _run_sse_trial(
            factory, n_events=n_events, use_redis_wakeup=True, event_interval_s=0.06
        )
        # Also test sparse-event idle polling reduction (e.g. 12 events @ 450ms spacing)
        # where 250ms polling executes redundant empty SELECTs between events.
        sparse_before = await _run_sse_trial(
            factory, n_events=12, use_redis_wakeup=False, event_interval_s=0.45
        )
        sparse_after = await _run_sse_trial(
            factory, n_events=12, use_redis_wakeup=True, event_interval_s=0.45
        )
        degradation = await _run_sse_disconnect_degradation_check(factory, n_events=10)
    finally:
        await engine.dispose()

    return {
        "dense_60_events": {
            "event_interval_ms": 60,
            "before": before,
            "after": after,
            "improvement": {
                "p50_reduction_pct": round(
                    (1.0 - after["p50_ms"] / before["p50_ms"]) * 100.0, 2
                ),
                "p95_reduction_pct": round(
                    (1.0 - after["p95_ms"] / before["p95_ms"]) * 100.0, 2
                ),
                "db_select_delta": after["db_select_polls"] - before["db_select_polls"],
            },
        },
        "sparse_12_events_idle_poll": {
            "event_interval_ms": 450,
            "before": sparse_before,
            "after": sparse_after,
            "improvement": {
                "p50_reduction_pct": round(
                    (1.0 - sparse_after["p50_ms"] / sparse_before["p50_ms"]) * 100.0, 2
                ),
                "p95_reduction_pct": round(
                    (1.0 - sparse_after["p95_ms"] / sparse_before["p95_ms"]) * 100.0, 2
                ),
                "db_select_reduction_pct": round(
                    (1.0 - sparse_after["db_select_polls"] / sparse_before["db_select_polls"])
                    * 100.0,
                    2,
                ),
            },
        },
        "redis_disconnect_degradation": degradation,
    }


def main() -> None:
    started_at = datetime.now(UTC).isoformat()
    bench_a = run_benchmark_a(n_tasks=100)
    bench_b = asyncio.run(run_benchmark_b())
    bench_c = asyncio.run(run_benchmark_c(n_events=60))

    payload = {
        "experiment": "exp-e52-backend-optimization",
        "timestamp_utc": started_at,
        "llm_calls": 0,
        "cost_cny": 0.0,
        "environment": {
            "postgres_url": "postgresql+asyncpg://***@127.0.0.1:5432/agenthub_e25_test",
            "redis_url": "redis://127.0.0.1:6379/0",
        },
        "benchmark_a_worker_pool": bench_a,
        "benchmark_b_api_admission": bench_b,
        "benchmark_c_sse_wakeup": bench_c,
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
