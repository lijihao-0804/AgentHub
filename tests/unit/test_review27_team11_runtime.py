"""Review 27. Synthetic Run dispatch, cancellation and ownership boundaries."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from packages.agent_runtime import runtime_service
from packages.agent_runtime.graph import dispatch_guard, execution_lease
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.agent_runtime.run_budget_ledger import RunBudgetAccount
from packages.agent_runtime.runtime_service import AgentRunService
from packages.approvals.models import Approval
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.dispatch import (
    DispatchFence,
    bind_dispatch_fence,
    check_dispatch,
    current_dispatch_fence,
)
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest
from tests.unit.test_coach_presentation_inference import _case, _deltas
from tests.unit.test_durable_run_stream import make_event
from tests.unit.test_review_run_admission_asgi import RUNS
from tests.unit.test_review_run_admission_asgi import api as api_fixture

api = api_fixture
pytestmark = pytest.mark.asyncio


@pytest.fixture
def store():
    # Use the application's actual queries, decisions and terminal event writer.
    # SQLite cannot check PG lock semantics and drops timezone information.
    engine = create_engine("sqlite://")
    metadata = MetaData()
    models = (AgentRun, AgentRunEvent, Approval, CoachBinding, CoachRequest, RunBudgetAccount)
    tables = {
        model: Table(
            model.__tablename__,
            metadata,
            *(
                Column(
                    col.name,
                    JSON() if isinstance(col.type, JSONB) else col.type,
                    primary_key=col.primary_key,
                )
                for col in model.__table__.columns
            ),
        )
        for model in models
    }
    metadata.create_all(engine)
    run_id, actor, workspace = uuid4(), uuid4(), uuid4()
    ctx = NS(
        workspace_id=str(workspace),
        user_id=str(actor),
        permissions={"agent_run", "workspace_read"},
        execution_origin="API",
        request_id="review-27",
    )

    @asynccontextmanager
    async def factory():
        with Session(engine, expire_on_commit=False) as session:

            async def scalar(query):
                row = session.scalar(query)
                if isinstance(row, AgentRun) and row.execution_lease_expires_at:
                    set_committed_value(
                        row,
                        "execution_lease_expires_at",
                        row.execution_lease_expires_at.replace(tzinfo=UTC),
                    )
                return row

            yield NS(
                scalar=scalar,
                scalars=AsyncMock(wraps=session.scalars),
                add=session.add,
                execute=AsyncMock(wraps=session.execute),
                commit=AsyncMock(wraps=session.commit),
                refresh=AsyncMock(wraps=session.refresh),
                get=AsyncMock(return_value=None),
            )

    def change(**attrs):
        with engine.begin() as conn:
            conn.execute(tables[AgentRun].update().values(**attrs))

    def rows(model):
        with engine.connect() as conn:
            return list(conn.execute(select(tables[model])))

    with engine.begin() as conn:
        conn.execute(
            tables[AgentRun]
            .insert()
            .values(
                id=run_id,
                workspace_id=workspace,
                agent_version_id=uuid4(),
                status="RUNNING",
                created_by=actor,
                is_evaluation=False,
                event_log_failed=False,
                model_step_count=0,
                tool_call_count=0,
            )
        )
    yield NS(
        factory=factory,
        service=AgentRunService(factory, summary_request_counter=None),
        run_id=run_id,
        actor=actor,
        workspace=workspace,
        ctx=ctx,
        engine=engine,
        tables=tables,
        change=change,
        rows=rows,
    )
    engine.dispose()


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("outcome", ["CLAIMED", "UNKNOWN_OUTCOME", "SUCCEEDED"])
async def test_force_cancel_consults_receipts_even_for_a_terminal_run(store, status, outcome):
    store.change(status=status)
    with store.engine.begin() as conn:
        conn.execute(
            store.tables[Approval]
            .insert()
            .values(
                workspace_id=store.workspace,
                run_id=store.run_id,
                id=uuid4(),
                execution_status=outcome,
                decision_status="APPROVED",
            )
        )
    for _ in range(2):
        result = await store.service.force_cancel(store.ctx, run_id=store.run_id)
        if outcome == "SUCCEEDED":
            assert result.status == status and not store.rows(AgentRunEvent)
        else:
            assert result.status == "NEEDS_ATTENTION"
            assert result.failure_code == "ACTION_RECONCILIATION_REQUIRED"
            assert len(store.rows(AgentRunEvent)) == 1
    assert store.rows(Approval)[0].execution_status == outcome


@pytest.mark.parametrize("method", ["cancel", "force_cancel"])
async def test_retired_wait_clears_owner_and_outbox(store, method):
    store.change(
        status="WAITING_APPROVAL",
        resume_pending=True,
        waiting_approval_id=uuid4(),
        execution_owner="resumer",
        execution_lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    await getattr(store.service, method)(store.ctx, run_id=store.run_id)
    (run,) = store.rows(AgentRun)
    assert run.status == "CANCELLED" and not run.resume_pending
    assert run.execution_owner is run.execution_lease_expires_at is run.waiting_approval_id is None
    assert store.rows(AgentRunEvent)[0].event_type == "run.cancelled"


def _lease(store, **kwargs):
    return execution_lease.run_execution_lease(
        store.factory,
        store.workspace,
        store.run_id,
        allowed_statuses={"RUNNING", "WAITING_APPROVAL"},
        **kwargs,
    )


@pytest.mark.parametrize("status", ["WAITING_APPROVAL", "RUNNING"])
@pytest.mark.parametrize("budgeted", [False, True])
async def test_evaluation_lease_needs_matching_actor_and_budget(store, status, budgeted):
    case_id = uuid4() if budgeted else None
    store.change(status=status, is_evaluation=True, thread_id=uuid4() if budgeted else None)
    if budgeted:
        with store.engine.begin() as conn:
            conn.execute(
                store.tables[RunBudgetAccount]
                .insert()
                .values(workspace_id=store.workspace, run_id=store.run_id, case_id=case_id)
            )
        with pytest.raises(AgentHubError, match="bound case budget"):
            async with _lease(store):
                pytest.fail("unbound budget")
    for actor in [None, uuid4()]:
        with pytest.raises(AgentHubError) as err:
            async with _lease(store, evaluation_actor=actor, case_id=case_id):
                pytest.fail("foreign executor")
        assert err.value.code == "EVALUATION_EXECUTOR_REQUIRED"
        assert store.rows(AgentRun)[0].execution_owner is None
    async with _lease(store, evaluation_actor=store.actor, case_id=case_id) as token:
        assert token and store.rows(AgentRun)[0].execution_owner == token
        store.change(status="SUCCEEDED")


async def test_renewal_retries_a_transient_pool_failure_in_a_new_session(store, monkeypatch):
    monkeypatch.setattr(execution_lease, "RENEW_SECONDS", 0.005)
    monkeypatch.setattr(execution_lease, "RENEW_RETRY_SECONDS", (0.001,))
    calls = 0
    retried = asyncio.Event()
    factory = store.factory

    @asynccontextmanager
    async def flaky():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise TimeoutError
        async with factory() as session:
            yield session
        if calls == 3:
            retried.set()

    store.factory = flaky
    async with _lease(store) as owner:
        expiry = store.rows(AgentRun)[0].execution_lease_expires_at
        await asyncio.wait_for(retried.wait(), 2)
        (row,) = store.rows(AgentRun)
        assert row.execution_lease_expires_at > expiry and row.execution_owner == owner
        store.change(status="SUCCEEDED")
    assert not store.rows(AgentRunEvent)


async def test_live_cancel_request_cannot_renew(store):
    async with _lease(store) as owner:
        await store.service.cancel(store.ctx, run_id=store.run_id)
        run = await store.service.get_run(store.ctx, store.run_id)
        assert run.status == "CANCEL_REQUESTED"
        assert not execution_lease._renew_locked(run, owner, datetime.now(UTC))
        store.change(status="CANCELLED")


@pytest.mark.parametrize("delivered", [False, True])
async def test_queue_failure_only_closes_an_unclaimed_run(store, delivered):
    if delivered:
        store.change(
            execution_owner="worker",
            execution_lease_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        )
    closed = await store.service.close_unstarted_stream(
        store.ctx, run_id=store.run_id, failure_code="RUN_DISPATCH_UNAVAILABLE"
    )
    assert closed is not delivered
    (row,) = store.rows(AgentRun)
    if delivered:
        assert (row.status, row.execution_owner) == ("RUNNING", "worker")
        assert not store.rows(AgentRunEvent)
    else:
        assert (row.status, row.failure_code) == ("FAILED", "RUN_DISPATCH_UNAVAILABLE")
        assert row.event_log_complete and row.execution_owner is None
        async with _lease(store) as late:
            assert late is None
        assert [event.event_type for event in store.rows(AgentRunEvent)] == ["run.failed"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("outcome", ["queued", "refused", "ack_lost"])
async def test_version_post_dispatches_once_and_never_runs_inline(api, stream, outcome):
    api.app.state.settings = api.app.state.settings.model_copy(
        update={"run_execution_in_worker": True}
    )
    run = api.prepared.run
    run.workspace_id = UUID(api.context.workspace_id)
    run.status = "RUNNING"
    run.input_text = "ok"
    run.created_at = run.started_at = datetime.now(UTC)
    run.created_by = uuid4()
    run.model_step_count = run.tool_call_count = 0
    run.effective_knowledge_snapshots = []
    for field in runtime_service.AgentRun.__table__.columns:
        if field.nullable:
            setattr(run, field.name, None)
    api.service.prepare_run = AsyncMock(return_value=run)
    api.service.get_run = AsyncMock(return_value=run)
    api.service.run = AsyncMock(side_effect=AssertionError("inline execution"))
    if outcome != "queued":
        api.queue.enqueue.side_effect = TimeoutError
        api.service.close_unstarted_stream.return_value = outcome == "refused"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app), base_url="http://test"
    ) as client:
        result = await client.post(RUNS + ("/stream" if stream else ""), json={"input": "ok"})
    api.queue.enqueue.assert_awaited_once_with(
        workspace_id=run.workspace_id, run_id=run.id, request_id=api.context.request_id
    )
    api.service.run.assert_not_awaited()
    if outcome == "refused":
        assert result.status_code == 503
        assert result.json()["error"]["code"] == "RUN_DISPATCH_UNAVAILABLE"
        assert not api.lifecycle
    else:
        assert result.status_code == (200 if stream else 201)
        if not stream:
            assert result.json()["id"] == str(run.id)
    if outcome == "queued":
        api.service.close_unstarted_stream.assert_not_awaited()
    else:
        api.service.close_unstarted_stream.assert_awaited_once_with(
            api.context, run_id=run.id, failure_code="RUN_DISPATCH_UNAVAILABLE"
        )


async def _leased_graph(store, mode, owner):
    case = _case(mode, "ok")
    graph = case.graph
    graph.run = await store.service.get_run(store.ctx, store.run_id)
    graph.run.input_text = "question"
    graph.execution_owner_token = owner
    graph.context = store.ctx
    graph.service.session_factory = store.factory
    graph.service._authoritative_run_context = AsyncMock(return_value=store.ctx)
    return case


@pytest.mark.parametrize("mode", ["sync", "stream"])
async def test_second_round_rechecks_actor_without_history_or_memory(store, mode):
    async with _lease(store) as owner:
        case = await _leased_graph(store, mode, owner)
        result = await case.graph.model(case.state)
        assert result["final_output"] == "ok"
        case.graph.service._authoritative_run_context.return_value = NS(
            **{**vars(store.ctx), "permissions": {"workspace_read"}}
        )
        case.state["model_round_count"] = 1
        result = await case.graph.model(case.state)
        assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
        assert result["run_status"] == "NEEDS_ATTENTION" and len(case.requests) == 1
        store.change(status="NEEDS_ATTENTION")


async def test_read_rechecks_after_admission_and_respects_parent(store):
    async with _lease(store) as owner:
        case = await _leased_graph(store, "sync", owner)
        graph = case.graph
        called = []

        async def read(**kwargs):
            await check_dispatch()
            called.append(kwargs["context"])
            graph.service._authoritative_run_context.side_effect = AgentHubError(
                "RUN_ACTOR_ACCESS_REVOKED", "Access changed.", 403
            )
            # A delayed transport must recheck before a subsequent send.
            await check_dispatch()
            pytest.fail("dispatch after revocation")

        graph.service.tool_runtime = NS(execute=read)
        parent = DispatchFence(AsyncMock(return_value=True), asyncio.Event(), None)
        with bind_dispatch_fence(parent):
            with pytest.raises(AgentHubError) as exc:
                await graph._execute_published_read(
                    case.state, {"name": "lookup", "arguments": {}, "tool_call_id": "r"}
                )
            assert exc.value.code == "RUN_ACTOR_ACCESS_REVOKED"
            assert current_dispatch_fence() is parent and parent.active.await_count == 2
        assert called == [store.ctx] and not parent.lost
        store.change(status="NEEDS_ATTENTION")


@pytest.mark.parametrize("mode", ["stream", "sync", "read"])
async def test_persisted_cancel_stops_waiting_io_without_waiting_for_renewal(
    store, monkeypatch, mode
):
    monkeypatch.setattr(dispatch_guard, "POLL_SECONDS", 0.01)
    entered, closed = asyncio.Event(), asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def stream(*args):
        await blocked()
        yield None

    async with _lease(store) as owner:
        case = await _leased_graph(store, mode, owner)
        graph = case.graph
        graph.service.model_gateway_factory = lambda _: NS(
            stream_resolved=stream, generate_resolved=blocked
        )
        graph.service.tool_runtime = NS(execute=blocked)
        operation = (
            graph._execute_published_read(
                case.state, {"name": "lookup", "arguments": {}, "tool_call_id": "r"}
            )
            if mode == "read"
            else graph.model(case.state)
        )
        task = asyncio.create_task(operation)
        await asyncio.wait_for(entered.wait(), 2)
        # Separate service instance, no event bus or shared in-memory registry.
        other = AgentRunService(store.factory, summary_request_counter=None)
        requested = await other.cancel(store.ctx, run_id=store.run_id)
        assert requested.status == "CANCEL_REQUESTED"
        if mode == "read":
            with pytest.raises(AgentHubError) as exc:
                await asyncio.wait_for(task, 2)
            assert exc.value.code == "RUN_CANCELLED"
        else:
            result = await asyncio.wait_for(task, 2)
            assert result["failure_code"] == "RUN_CANCELLED" and not _deltas(graph)
        assert closed.is_set()
        result = await store.service._complete_run(
            store.ctx,
            store.run_id,
            execution_owner_token=owner,
            status="FAILED",
            failure_code="RUN_CANCELLED",
            final_output=None,
            model_step_count=1,
            tool_call_count=0,
            usage_records=[],
        )
        assert result.status == "CANCELLED" and result.failure_code is None
    assert store.rows(AgentRun)[0].execution_owner is None
    assert [event.event_type for event in store.rows(AgentRunEvent)] == ["run.cancelled"]


async def test_http_detach_does_not_kill_another_registry_follower(store, monkeypatch):
    service = store.service
    service.stream_grace_seconds = 0.001
    run = await service.get_run(store.ctx, store.run_id)
    release = asyncio.Event()

    async def produce(context, run, version_id, queue, emitter, holder):
        try:
            await queue.put(make_event(1))
            await release.wait()
        finally:
            await queue.put(None)

    monkeypatch.setattr(service, "_produce_stream", produce)
    stream = service.stream(
        store.ctx,
        agent_version_id=run.agent_version_id,
        input_text="",
        prepared_run=run,
        graceful_disconnect=True,
    )
    await anext(stream)
    hub = service.stream_registry.get(run.id)
    await stream.aclose()
    other = AgentRunService(store.factory, summary_request_counter=None)
    follow = other.attach_stream(store.ctx, run_id=run.id, poll_seconds=0.005)
    pending = asyncio.create_task(anext(follow))
    try:
        await asyncio.sleep(0.03)
        assert not pending.done() and not hub.closed and not hub.subscriber_count
        store.change(status="FAILED")
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 2)
    finally:
        release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await hub.wait_closed()


async def test_direct_stream_abort_finalizes_only_once_and_inside_owner(store, monkeypatch):
    service = store.service
    run = await service.get_run(store.ctx, store.run_id)
    entered = asyncio.Event()
    owners = []
    complete = service._complete_run

    async def annotate(*args, **kwargs):
        (current,) = store.rows(AgentRun)
        owners.append(current.execution_owner)
        assert current.execution_owner == kwargs["execution_owner_token"]
        return await complete(*args, **kwargs)

    async def produce(context, run, version_id, queue, *args, **kwargs):
        await queue.put(make_event(1))
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "_produce_stream_body", produce)
    monkeypatch.setattr(service, "_complete_run", annotate)
    stream = service.stream(
        store.ctx, agent_version_id=run.agent_version_id, input_text="", prepared_run=run
    )
    await anext(stream)
    await entered.wait()
    await asyncio.wait_for(stream.aclose(), 2)
    assert len(owners) == 1 and owners[0]
    (row,) = store.rows(AgentRun)
    assert row.execution_owner is None and row.failure_code == "AGENT_STREAM_CANCELLED"
    assert [event.event_type for event in store.rows(AgentRunEvent)] == ["run.failed"]


@pytest.mark.parametrize("operation", ["resume", "execute"])
async def test_service_rejects_production_evaluation_delivery_before_any_graph(store, operation):
    store.change(
        status="WAITING_APPROVAL" if operation == "resume" else "RUNNING",
        is_evaluation=True,
    )
    service = store.service
    service._resume_owned = AsyncMock()
    service._execute_prepared_run_owned = AsyncMock()
    with pytest.raises(AgentHubError) as denied:
        if operation == "resume":
            await service.resume(store.ctx, run_id=store.run_id, approval_id=uuid4())
        else:
            await service.execute_prepared_run(store.ctx, run_id=store.run_id)
    assert denied.value.code == "EVALUATION_EXECUTOR_REQUIRED"
    service._resume_owned.assert_not_awaited()
    service._execute_prepared_run_owned.assert_not_awaited()
    assert store.rows(AgentRun)[0].execution_owner is None


async def test_revocation_stops_an_inflight_provider(store, monkeypatch):
    monkeypatch.setattr(dispatch_guard, "POLL_SECONDS", 0.005)
    monkeypatch.setattr(dispatch_guard, "ACTOR_REFRESH_SECONDS", 0)
    entered = asyncio.Event()
    closed = asyncio.Event()

    async def stalled(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async with _lease(store) as owner:
        case = await _leased_graph(store, "sync", owner)
        graph = case.graph
        graph.service.model_gateway_factory = lambda _: NS(generate_resolved=stalled)
        task = asyncio.create_task(graph.model(case.state))
        await asyncio.wait_for(entered.wait(), 2)
        graph.service._authoritative_run_context.side_effect = AgentHubError(
            "RUN_ACTOR_ACCESS_REVOKED", "Actor disabled.", 403
        )
        result = await asyncio.wait_for(task, 2)
        assert result["failure_code"] == "RUN_ACTOR_ACCESS_REVOKED"
        assert result["run_status"] == "NEEDS_ATTENTION" and closed.is_set()
        store.change(status="NEEDS_ATTENTION")


@pytest.mark.parametrize("change", ["cancel", "downgrade"])
async def test_read_queued_before_actor_change_never_reaches_transport(store, monkeypatch, change):
    monkeypatch.setattr(dispatch_guard, "POLL_SECONDS", 0.005)
    entered, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def admit(*args):
        entered.set()
        await release.wait()
        yield None

    async with _lease(store) as owner:
        case = await _leased_graph(store, "sync", owner)
        graph = case.graph
        graph.service.tool_runtime = NS(execute=AsyncMock())
        graph._read_budget = NS(used=0, admit=admit, binding_failure=None)
        state = case.state
        state["pending_tool_calls"] = [{"name": "lookup", "arguments": {}, "tool_call_id": "r"}]
        task = asyncio.create_task(graph.read_execute(state))
        await asyncio.wait_for(entered.wait(), 2)
        if change == "cancel":
            await store.service.cancel(store.ctx, run_id=store.run_id)
        else:
            graph.service._authoritative_run_context.return_value = NS(
                **{**vars(store.ctx), "permissions": {"workspace_read"}}
            )
            release.set()
        with pytest.raises(AgentHubError) as err:
            await asyncio.wait_for(task, 2)
        assert err.value.code == (
            "RUN_CANCELLED" if change == "cancel" else "RUN_ACTOR_ACCESS_REVOKED"
        )
        graph.service.tool_runtime.execute.assert_not_awaited()
        store.change(status="CANCELLED" if change == "cancel" else "NEEDS_ATTENTION")


async def test_late_unknown_child_wins_over_forced_terminal_cancel(store):
    store.change(
        status="FAILED",
        subtask_checkpoints={"results": {"child": {"trace": {"unknown": True}}}},
    )
    result = await store.service.force_cancel(store.ctx, run_id=store.run_id)
    assert (result.status, result.failure_code) == ("NEEDS_ATTENTION", "UNKNOWN_OUTCOME")
    assert store.rows(AgentRun)[0].subtask_checkpoints


async def test_immediate_abort_before_first_producer_tick_closes_the_queue(store, monkeypatch):
    run = await store.service.get_run(store.ctx, store.run_id)
    produce = AsyncMock(side_effect=AssertionError("producer started"))
    monkeypatch.setattr(store.service, "_produce_stream", produce)
    hub = await store.service.open_stream(
        store.ctx, agent_version_id=run.agent_version_id, input_text="", prepared_run=run
    )
    # Do not yield to create_task before requesting shutdown.
    async with asyncio.timeout(2):
        await hub.abort_if_unwatched()
    produce.assert_not_awaited()
    assert hub.closed and store.rows(AgentRun)[0].failure_code == "AGENT_STREAM_CANCELLED"
    assert len(store.rows(AgentRunEvent)) == 1
