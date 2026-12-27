"""Standalone SSE admission and positive last-leave evidence, no external services."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table
from sqlalchemy.dialects.postgresql import JSONB

from packages.agent_runtime import runtime_service
from packages.agent_runtime.models import AgentRun, AgentRunEvent, RunStep
from packages.agent_runtime.runtime_service import AgentRunService
from packages.agent_runtime.streaming import subscriptions as subs
from packages.agent_runtime.streaming.event_wakeup import RedisRunEventWakeup
from tests.unit.test_durable_run_stream import make_event
from tests.unit.test_review27_team11_runtime import _lease
from tests.unit.test_review27_team11_runtime import store as run_store
from tests.unit.test_review_run_admission_asgi import RUNS, _post_stream
from tests.unit.test_review_run_admission_asgi import api as api_fixture

api = api_fixture
base = run_store
pytestmark = pytest.mark.asyncio


class Redis:
    def __init__(self):
        self.values = {}
        self.observed = asyncio.Event()

    async def set(self, key, value, *, ex):
        assert ex > 3600
        self.values[key] = value

    async def get(self, key):
        value = self.values.get(key)
        if value:
            self.observed.set()
        return value

    async def publish(self, *args):
        return 0

    def bus(self):
        return RedisRunEventWakeup("memory://", client_factory=lambda _: self)


@pytest.fixture
def store(base, monkeypatch):
    table = Table(
        RunStep.__tablename__,
        MetaData(),
        *(
            Column(
                col.name,
                JSON() if isinstance(col.type, JSONB) else col.type,
                primary_key=col.primary_key,
            )
            for col in RunStep.__table__.columns
        ),
    )
    table.create(base.engine)
    base.tables[RunStep] = table
    base.redis = Redis()
    base.service.event_wakeup = base.redis.bus()
    base.service.stream_grace_seconds = 0.025
    base.other = AgentRunService(
        base.factory, event_wakeup=base.redis.bus(), summary_request_counter=None
    )
    monkeypatch.setattr(subs, "_POLL_SECONDS", 0.002)
    return base


async def _arm(store):
    run = await store.service.get_run(store.ctx, store.run_id)
    async with store.factory() as session:
        session.add(subs.admission_guard(run))
        await session.commit()
    return run


def _state(store):
    return store.rows(RunStep)[0].safe_metadata["sse_grace_v1"]


async def _follow(store, *, preflight=False):
    async def replay(**kwargs):
        assert _state(store)["active"] > 0
        return [make_event(1)]

    store.other.event_reader.read_after = replay
    current = (
        await store.other.prepare_attach_stream(store.ctx, run_id=store.run_id)
        if preflight
        else None
    )
    follower = store.other.attach_stream(store.ctx, run_id=store.run_id, prepared_run=current)
    assert (await anext(follower)).sequence == 1
    return follower


@pytest.mark.parametrize("worker", [False, True])
async def test_only_standalone_sse_requests_opt_in(api, worker):
    api.app.state.settings.run_execution_in_worker = worker
    await _post_stream(api, RUNS)
    assert api.service.prepare_stream.await_args.kwargs["reconnectable"] is True
    assert api.queue.enqueue.await_count == int(worker)


@pytest.mark.parametrize("worker", [False, True])
async def test_reconnect_across_registries_then_last_leave_closes_once(store, monkeypatch, worker):
    service = store.service
    run = await _arm(store)
    started = asyncio.Event()
    observed = asyncio.Event()

    async def produce(context, run, version, queue, *args, execution_owner_token):
        await queue.put(make_event(1))
        started.set()
        while store.rows(AgentRun)[0].status == "RUNNING":
            await asyncio.sleep(0.002)
        assert store.rows(AgentRun)[0].status == "CANCEL_REQUESTED"
        observed.set()
        await service._complete_run(
            context,
            run.id,
            execution_owner_token=execution_owner_token,
            status="FAILED",
            failure_code="RUN_CANCELLED",
            final_output=None,
            model_step_count=1,
            tool_call_count=0,
            usage_records=[],
        )

    monkeypatch.setattr(service, "_produce_stream_body", produce)
    options = dict(agent_version_id=run.agent_version_id, input_text="", prepared_run=run)
    if worker:
        hub = await service.open_stream(store.ctx, **options, detached=True)
        await asyncio.wait_for(started.wait(), 2)
        first = await _follow(store)
    else:
        first = service.stream(store.ctx, **options, graceful_disconnect=True)
        await asyncio.wait_for(anext(first), 2)
        hub = service.stream_registry.get(run.id)
    assert store.other.stream_registry.get(run.id) is None
    try:
        await first.aclose()
        await asyncio.wait_for(store.redis.observed.wait(), 2)
        old = _state(store)["idle"]
        second = await _follow(store)
        third = await _follow(store)
        assert _state(store)["active"] == 2 and _state(store)["idle"] is None
        await second.aclose()
        await second.aclose()
        await asyncio.sleep(0.07)
        assert _state(store)["active"] == 1
        assert not hub.closed and store.rows(AgentRun)[0].status == "RUNNING"
        await third.aclose()
        assert _state(store)["idle"] not in (None, old)
        await asyncio.wait_for(hub.wait_closed(), 2)
        assert observed.is_set()
        (final,) = store.rows(AgentRun)
        assert final.status == "CANCELLED" and final.execution_owner is None
        assert [e.event_type for e in store.rows(AgentRunEvent)] == ["run.cancelled"]
    finally:
        if not hub.closed:
            await hub.abort_if_unwatched()


@pytest.mark.parametrize(
    "change",
    [
        {"execution_owner": "other"},
        {"execution_lease_expires_at": datetime.now(UTC) - timedelta(minutes=1)},
        {"status": "WAITING_APPROVAL"},
        {"waiting_approval_id": uuid4()},
        {"resume_pending": True},
        {"status": "SUCCEEDED"},
        {"thread_id": uuid4()},
        {"is_evaluation": True},
    ],
)
async def test_final_check_under_run_lock_rejects_changed_owner_or_scope(store, change):
    run = await _arm(store)
    store.change(
        execution_owner="owner", execution_lease_expires_at=datetime.now(UTC) + timedelta(minutes=1)
    )
    assert await subs._bind_producer(store.factory, run, "owner")
    follower = await _follow(store)
    await follower.aclose()
    proof = subs.IdleProof("owner", _state(store)["idle"])
    store.change(**change)
    await store.service.cancel(store.ctx, run_id=run.id, idle_proof=proof)
    assert store.rows(AgentRun)[0].status == change.get("status", "RUNNING")
    assert not store.rows(AgentRunEvent)


@pytest.mark.parametrize(
    "case", ["unarmed", "never_joined", "lost", "redis_down", "stale", "missing", "bad"]
)
async def test_no_automatic_cancel_without_confirmed_leave(store, case, monkeypatch):
    service, bus = store.service, store.service.event_wakeup
    if case == "unarmed":
        run = await service.get_run(store.ctx, store.run_id)
        async with subs.subscription(service, run):
            assert not store.rows(RunStep)
    else:
        run = await _arm(store)
    async with _lease(store) as owner:
        if case not in {"unarmed", "never_joined"}:
            follower = await _follow(store)
            await follower.aclose()
        if case == "lost":
            # A replica stopped without leaving. Old Redis evidence survives.
            await subs._change(store.factory, store.workspace, run.id, joining=True)
        elif case == "redis_down":
            monkeypatch.setattr(store.redis, "get", AsyncMock(side_effect=TimeoutError))
        elif case == "missing":
            store.redis.values.clear()
        else:
            await bus.record_idle(store.workspace, run.id, "?" if case == "bad" else uuid4().hex)
        async with subs.monitor(service, store.ctx, run, owner):
            await asyncio.sleep(0.08)
            assert store.rows(AgentRun)[0].status == "RUNNING"
        store.change(status="SUCCEEDED")


async def test_idle_witness_is_scoped_and_rejoin_invalidates_obsolete_commit(store):
    service, bus = store.service, store.service.event_wakeup
    run = await _arm(store)
    async with _lease(store) as owner:
        assert await subs._bind_producer(store.factory, run, owner)
        first = await _follow(store)
        await first.aclose()
        old = await bus.read_idle(store.workspace, run.id)
        assert old and old == _state(store)["idle"]
        assert await bus.read_idle(uuid4(), run.id) is None
        assert await bus.read_idle(store.workspace, uuid4()) is None
        second = await _follow(store)
        await second.aclose()
        assert _state(store)["idle"] != old
        result = await service.cancel(
            store.ctx, run_id=run.id, idle_proof=subs.IdleProof(owner, old)
        )
        assert result.status == "RUNNING"
        store.change(status="SUCCEEDED")


@pytest.mark.parametrize("mode", ["post", "internal", "sse", "evaluation", "no_redis"])
async def test_only_new_http_sse_writes_a_guard_in_the_admission_transaction(
    store, mode, monkeypatch
):
    service = store.service
    store.ctx.research_profile = None
    spec = {"spec_schema_version": 1}
    version = SimpleNamespace(
        resolved_spec=spec,
        spec_schema_version=1,
        resolved_spec_hash=runtime_service.canonical_json_hash(spec),
    )
    inserted = []

    def flush():
        inserted[0].id = uuid4()

    session = SimpleNamespace(
        add=inserted.append,
        get=AsyncMock(return_value=None),
        scalar=AsyncMock(return_value=version),
        flush=AsyncMock(side_effect=flush),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )

    @asynccontextmanager
    async def factory():
        yield session

    service.session_factory = factory
    monkeypatch.setattr(runtime_service, "parse_frozen_agent_spec", lambda *a, **k: spec)
    service._resolve_effective_snapshots = AsyncMock(return_value=[])
    service._resolve_effective_wiki_publications = AsyncMock(return_value=[])
    if mode == "evaluation":
        store.ctx.execution_origin = "EVALUATION"
    if mode == "no_redis":
        service.event_wakeup = None
    kwargs = dict(agent_version_id=uuid4(), input_text="synthetic")
    if mode == "post":
        await service.prepare_run(store.ctx, **kwargs)
    else:
        await service.prepare_stream(store.ctx, **kwargs, reconnectable=mode != "internal")
    session.commit.assert_awaited_once()
    if mode == "sse":
        run, guard = inserted
        assert guard.agent_run_id == run.id and guard.sequence_number == 0
        assert guard.workspace_id == run.workspace_id and guard.kind == "GUARD"
    else:
        assert len(inserted) == 1


async def test_database_only_public_get_still_vetoes_abandonment(store):
    run = await _arm(store)
    async with _lease(store) as owner:
        assert await subs._bind_producer(store.factory, run, owner)
        first = await _follow(store)
        await first.aclose()
        prior = _state(store)["idle"]
        store.other.event_wakeup = None
        second = await _follow(store, preflight=True)
        try:
            result = await store.service.cancel(
                store.ctx, run_id=run.id, idle_proof=subs.IdleProof(owner, prior)
            )
            assert result.status == "RUNNING" and _state(store)["active"] == 1
        finally:
            await second.aclose()
        assert _state(store)["idle"] != prior
        assert await store.service.event_wakeup.read_idle(store.workspace, run.id) == prior
        store.change(status="SUCCEEDED")


async def test_pre_dispatch_leave_can_arm_only_the_first_worker(store):
    run = await _arm(store)
    first = await _follow(store)
    await first.aclose()
    store.change(
        execution_owner="worker1",
        execution_lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    assert await subs._bind_producer(store.factory, run, "worker1")
    proof = _state(store)["idle"]
    store.change(execution_owner="worker2")
    assert not await subs._bind_producer(store.factory, run, "worker2")
    result = await store.service.cancel(
        store.ctx, run_id=run.id, idle_proof=subs.IdleProof("worker2", proof)
    )
    assert result.status == "RUNNING"


async def test_interrupted_first_enrollment_does_not_strand_unstarted_row(store, monkeypatch):
    run = await _arm(store)
    monkeypatch.setattr(subs, "_change", AsyncMock(side_effect=asyncio.CancelledError))
    stream = store.service.stream(
        store.ctx,
        agent_version_id=run.agent_version_id,
        input_text="",
        prepared_run=run,
        graceful_disconnect=True,
    )
    with pytest.raises(asyncio.CancelledError):
        await anext(stream)
    (row,) = store.rows(AgentRun)
    assert row.status == "FAILED" and row.failure_code == "AGENT_STREAM_CANCELLED"
    assert row.execution_owner is None and len(store.rows(AgentRunEvent)) == 1


async def test_failed_monitor_bootstrap_preserves_normal_execution(store, monkeypatch):
    run = await _arm(store)
    monkeypatch.setattr(subs, "_bind_producer", AsyncMock(side_effect=TimeoutError))
    async with _lease(store) as owner, subs.monitor(store.service, store.ctx, run, owner):
        assert store.rows(AgentRun)[0].status == "RUNNING"
        store.change(status="SUCCEEDED")


async def test_uncertain_departure_never_retries_a_decrement(store, monkeypatch):
    run = await _arm(store)
    first, second = await _follow(store), await _follow(store)
    original = subs._change

    async def lost_commit(*args, **kwargs):
        await original(*args, **kwargs)
        raise TimeoutError

    with monkeypatch.context() as patch:
        change = AsyncMock(side_effect=lost_commit)
        patch.setattr(subs, "_change", change)
        await first.aclose()
        change.assert_awaited_once()
    assert _state(store)["active"] == 1
    assert await store.service.event_wakeup.read_idle(store.workspace, run.id) is None
    await second.aclose()
    assert _state(store)["idle"]
