"""MA-08/09. Requires a disposable loopback PostgreSQL and optionally Redis."""

import asyncio
import multiprocessing
import os
from decimal import Decimal
from urllib.parse import urlsplit

import pytest
from redis.asyncio import Redis
from sqlalchemy import event, select, update

from packages.agent_runtime.event_wakeup import RedisRunEventWakeup, run_events_channel
from packages.agent_runtime.events import AgentEventEmitter, AgentEventType
from packages.agent_runtime.model_budget_adapter import RunBudgetAttemptAdapter
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.agent_runtime.research_checkpoint import ResearchCheckpoint
from packages.agent_runtime.research_runtime import execute_research_subagents
from packages.agent_runtime.run_budget_ledger import RunBudgetAttempt, RunBudgetLedger
from packages.agent_runtime.runtime_graph import _AgentRunGraph
from packages.agent_runtime.streaming.event_store import RunEventRecorder
from packages.core.database import create_database
from packages.model_gateway.run_budget_adapter import AttemptCostUpperBound
from tests.integration.test_hidden_runtime_recovery import seed_run
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL, _async_database_url
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.support.ae6b_database_urls import require_isolated_test_database_url
from tests.unit.test_model_gateway_run_budget import FakePriceSource
from tests.unit.test_research_runtime import ARGS, RESPONSE, TASK, harness

REDIS_URL = os.environ.get("AGENTHUB_MA_TEST_REDIS_URL")
SIBLINGS = {"subtasks": [TASK, {**TASK, "objective": "Review secondary sources"}]}
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

if TEST_DATABASE_URL:
    db_url = require_isolated_test_database_url(TEST_DATABASE_URL)
    if db_url.host != "127.0.0.1" or not db_url.port or db_url.query:
        pytest.skip("requires loopback test database", allow_module_level=True)


def _worker(factory, run, *, ledger=False):
    graph, state, send, _ = harness()
    graph.run = run
    graph.context.workspace_id = str(run.workspace_id)
    graph._checkpoint_active = True
    graph.execution_owner_token = None
    graph.service.session_factory = factory
    graph.service.model_attempt_budget_factory = None
    if ledger:
        graph.service.model_attempt_budget_factory = lambda run, number: RunBudgetAttemptAdapter(
            factory,
            workspace_id=run.workspace_id,
            run_id=run.id,
            call_identity=f"round-{number}",
            price_source=FakePriceSource(AttemptCostUpperBound(Decimal("0.03"), "USD", "test")),
        )
    state["model_round_count"] = 1
    state["runtime"].pop("max_cost_micro_usd")
    return graph, state, send


def _crashing_worker(run_id, window, charges):
    async def execute():
        engine, factory = create_database(_async_database_url(TEST_DATABASE_URL))
        async with factory() as session:
            run = await session.get(AgentRun, run_id)
        graph, state, send = _worker(factory, run, ledger=window == "ledger_commit")
        save = ResearchCheckpoint.save
        committed = asyncio.Event()

        async def terminal(*args, **kwargs):
            if window in {"before_commit", "ledger_commit"}:
                # The UPDATE has executed. PostgreSQL must roll it back on disconnect.
                event.listen(engine.sync_engine, "commit", lambda conn: os._exit(76), once=True)
            await save(*args, **kwargs)
            if window == "mixed":
                committed.set()
                return
            os._exit(77)

        async def billed(profile, credential, request):
            secondary = window == "mixed" and "secondary" in request.messages[-1].content
            if secondary:
                await committed.wait()
            with charges.open("ab") as stream:
                stream.write(b"x")
            if secondary:
                os._exit(79)
            if window == "before_reply":
                os._exit(75)
            if window == "receipt_commit":
                event.listen(engine.sync_engine, "commit", lambda conn: os._exit(78), once=True)
            return RESPONSE

        ResearchCheckpoint.save = terminal
        send.side_effect = billed
        await execute_research_subagents(graph, state, SIBLINGS if window == "mixed" else ARGS)

    asyncio.run(execute())


@pytest.mark.parametrize(
    "window,code",
    [
        ("before_reply", 75),
        ("receipt_commit", 78),
        ("before_commit", 76),
        ("ledger_commit", 76),
        ("after_commit", 77),
        ("mixed", 79),
    ],
)
async def test_process_loss_restarts_from_pg_without_resending(db_factory, tmp_path, window, code):
    _, run = await seed_run(db_factory)
    ledger = window == "ledger_commit"
    if ledger:
        async with db_factory.begin() as session:
            await RunBudgetLedger().create_account(
                session,
                workspace_id=run.workspace_id,
                run_id=run.id,
                currency="USD",
                limit_amount=Decimal("1"),
            )
    charges = tmp_path / "charges"
    process = multiprocessing.get_context("spawn").Process(
        target=_crashing_worker, args=(run.id, window, charges)
    )
    process.start()
    try:
        await asyncio.to_thread(process.join, 60)
        assert process.exitcode == code
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()

    for _ in range(2):
        graph, state, send = _worker(db_factory, run, ledger=ledger)
        result = await execute_research_subagents(
            graph, state, SIBLINGS if window == "mixed" else ARGS
        )
        send.assert_not_awaited()
        if window == "mixed":
            assert charges.read_bytes() == b"xx"
            assert result.error_code == "UNKNOWN_OUTCOME"
            paid, pending = state["usage_records"]
            assert paid["worker_slot"] == 0 and paid["cost"]["amount"] == Decimal("0.02")
            assert pending["worker_slot"] == 1 and pending["cost"] is None
            assert pending["attempt_status"] == "UNKNOWN"
            continue
        assert charges.read_bytes() == b"x"
        (receipt,) = state["usage_records"]
        if window in {"before_reply", "receipt_commit"}:
            assert receipt["attempt_status"] == "UNKNOWN"
            assert receipt["cost"] is receipt["usage"] is None
        else:
            assert receipt["cost"]["amount"] == Decimal("0.02")
            assert receipt["usage"]["total_tokens"] == 11
        if window == "after_commit":
            assert result.data["subagent_results"][0]["status"] == "SUCCEEDED"
            assert len(state["research_sessions"]) == 1
        else:
            assert result.error_code == "UNKNOWN_OUTCOME"
            assert not state.get("research_sessions")
    if ledger:
        async with db_factory() as session:
            query = select(RunBudgetAttempt.status).where(RunBudgetAttempt.run_id == run.id)
            assert (await session.scalars(query)).all() == ["RESERVED"]


async def test_two_prepared_workers_only_one_dispatch(db_factory, monkeypatch):
    _, run = await seed_run(db_factory)
    workers = [_worker(db_factory, run) for _ in range(2)]
    barrier = asyncio.Barrier(2)
    prepare = ResearchCheckpoint.prepare

    async def simultaneous(self):
        await prepare(self)
        await barrier.wait()

    monkeypatch.setattr(ResearchCheckpoint, "prepare", simultaneous)
    results = await asyncio.wait_for(
        asyncio.gather(*(execute_research_subagents(g, s, ARGS) for g, s, _ in workers)), 10
    )
    assert sum(send.await_count for _, _, send in workers) == 1
    assert {result.error_code for result in results} == {None, "UNKNOWN_OUTCOME"}
    assert sum(len(state["usage_records"]) for _, state, _ in workers) == 1


@pytest.mark.skipif(not REDIS_URL, reason="dedicated Redis required")
async def test_redis_burst_progress_and_committed_cancel(db_factory, monkeypatch):
    url = urlsplit(REDIS_URL)
    assert url.scheme == "redis" and url.hostname == "127.0.0.1" and url.port and not url.query
    monkeypatch.setattr(
        "packages.agent_runtime.research_progress.DEFAULT_WAKEUP_FALLBACK_SECONDS", 60
    )
    _, run = await seed_run(db_factory)
    graph, state, send = _worker(db_factory, run)
    bus = graph.service.event_wakeup = RedisRunEventWakeup(REDIS_URL)
    graph.emitter = AgentEventEmitter(
        run_id=str(run.id), agent_version_id=str(run.agent_version_id)
    )
    graph.event_recorder = RunEventRecorder(
        db_factory, workspace_id=run.workspace_id, run_id=run.id, event_wakeup=bus
    )
    graph.event_queue = None
    graph.mode = "invoke"
    graph._stop_if_requested = _AgentRunGraph._stop_if_requested.__get__(graph)
    graph._emit = _AgentRunGraph._emit.__get__(graph)
    entered = asyncio.Event()
    interrupted = []

    async def block(*args):
        if send.await_count == 3:
            entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            interrupted.append(True)

    send.side_effect = block
    args = {"subtasks": [{**TASK, "objective": f"Review source {i}"} for i in range(3)]}
    channel = run_events_channel(run.id)
    async with Redis.from_url(REDIS_URL) as client, bus.subscribe(run.id) as observer:
        assert observer is not None
        task = asyncio.create_task(execute_research_subagents(graph, state, args))
        try:
            await asyncio.wait_for(entered.wait(), 8)
            assert await observer.wait(timeout_seconds=2)
            assert (await client.pubsub_numsub(channel))[0][1] == 2
            assert all(await asyncio.gather(*(bus.notify(run.id) for _ in range(96))))
            assert not task.done()
            async with db_factory.begin() as session:
                await session.execute(
                    update(AgentRun).where(AgentRun.id == run.id).values(status="CANCEL_REQUESTED")
                )
            assert await bus.notify(run.id)
            result = await asyncio.wait_for(task, 5)
            assert result.error_code == "UNKNOWN_OUTCOME"
            assert len(interrupted) == send.await_count == 3
            assert (await client.pubsub_numsub(channel))[0][1] == 1
            async with db_factory() as session:
                events = (
                    await session.scalars(
                        select(AgentRunEvent)
                        .where(AgentRunEvent.agent_run_id == run.id)
                        .order_by(AgentRunEvent.sequence)
                    )
                ).all()
            assert [e.sequence for e in events] == list(range(1, 7))
            assert all(e.event_type == AgentEventType.SUBAGENT_PROGRESS for e in events)
            assert all(set(e.payload) == {"delegation_id", "slot", "status"} for e in events)
            for slot in range(3):
                assert [e.payload["status"] for e in events if e.payload["slot"] == slot] == [
                    "STARTED",
                    "UNKNOWN_OUTCOME",
                ]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bus.aclose()
