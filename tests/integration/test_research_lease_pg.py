"""Production Run entry point with PostgreSQL checkpoints, real lease and synthetic provider."""

import asyncio
import multiprocessing
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update

from apps.run_policies import run_policies
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.model_budget_adapter import RunBudgetAttemptAdapter
from packages.agent_runtime.models import AgentRun, AgentRunEvent, RunStep
from packages.agent_runtime.research_subagents import DELEGATE_RESEARCH_SUBTASKS
from packages.agent_runtime.run_budget_ledger import RunBudgetAttempt, RunBudgetLedger
from packages.agent_runtime.runtime_service import AgentRunService
from packages.core.database import create_database
from packages.model_gateway.contracts import ModelToolCall
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.model_gateway.run_budget_adapter import AttemptCostUpperBound
from tests.integration.test_m4c_agent_runtime import _calculator_spec, _seed
from tests.integration.test_m5a_approval_runtime import TEST_DATABASE_URL, _async_database_url
from tests.integration.test_m5a_approval_runtime import db_factory as db_factory
from tests.integration.test_m5a_approval_runtime import migrated_database as migrated_database
from tests.support.ae6b_database_urls import require_isolated_test_database_url
from tests.unit.test_model_gateway_run_budget import FakePriceSource
from tests.unit.test_research_runtime import RESPONSE

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

if TEST_DATABASE_URL:
    url = require_isolated_test_database_url(TEST_DATABASE_URL)
    if url.host != "127.0.0.1" or not url.port or url.query:
        pytest.skip("requires disposable loopback PostgreSQL", allow_module_level=True)


class Provider:
    def __init__(self, mode):
        self.mode = mode
        self.calls = 0
        self.workers = 0
        self.committed = asyncio.Event()

    async def complete(self, profile, credential, request):
        self.calls += 1
        if self.calls == 1:
            tasks = [{"role": "analyst", "objective": q} for q in ("Review sums", "Review ratios")]
            return replace(
                RESPONSE,
                content="",
                tool_calls=(
                    ModelToolCall(DELEGATE_RESEARCH_SUBTASKS, {"subtasks": tasks}, "delegate"),
                ),
            )
        if not any(t.name == DELEGATE_RESEARCH_SUBTASKS for t in request.tools):
            self.workers += 1
            if self.mode == "timeout":
                raise TimeoutError
            if self.mode == "crash" and self.workers == 2:
                await self.committed.wait()
                os._exit(81)
        return RESPONSE


def _service(factory, provider):
    prices = FakePriceSource(AttemptCostUpperBound(Decimal("0.03"), "USD", "test"))

    def budget(run, number):
        return RunBudgetAttemptAdapter(
            factory,
            workspace_id=run.workspace_id,
            run_id=run.id,
            call_identity=f"round-{number}",
            price_source=prices,
        )

    return AgentRunService(
        factory,
        model_gateway_factory=lambda session: SqlAlchemyModelGateway(session, adapter=provider),
        model_attempt_budget_factory=budget,
        checkpoint_adapter=LangGraphCheckpointAdapter(TEST_DATABASE_URL),
        **run_policies(),
    )


async def _prepare(factory, service, *, wall_limit=None):
    async with factory.begin() as session:
        await session.execute(text("CREATE SCHEMA IF NOT EXISTS langgraph_checkpoint"))
    async with service.checkpoint_adapter.checkpointer() as saver:
        await saver.setup()
    async with factory() as session:
        base = await _seed(
            session,
            label=uuid4().hex,
            tool_spec=_calculator_spec(),
            runtime={
                **({"max_wall_seconds": wall_limit} if wall_limit else {}),
                "subagents": {
                    "enabled": True,
                    "templates": [
                        {
                            "template_id": "analyst",
                            "allowed_tools": ["calculator"],
                            "system_prompt": "Review data.",
                        }
                    ],
                },
            },
        )
    context = base["context"].model_copy(
        update={"permissions": frozenset({"agent_run", "tool_run", "workspace_read"})}
    )
    run = await service.prepare_run(
        context, agent_version_id=base["version"].id, input_text="Review two sources"
    )
    if service.model_attempt_budget_factory is None:
        return context, run
    async with factory.begin() as session:
        await RunBudgetLedger().create_account(
            session,
            workspace_id=run.workspace_id,
            run_id=run.id,
            currency="USD",
            limit_amount=Decimal("1"),
        )
    return context, run


@pytest.mark.parametrize("mode", ["timeout", "success"])
@pytest.mark.parametrize("with_ledger", [False, True])
async def test_production_parent_ledger_and_finish(db_factory, mode, with_ledger):
    provider = Provider(mode)
    service = _service(db_factory, provider)
    if not with_ledger:
        service.model_attempt_budget_factory = None
    context, run = await _prepare(db_factory, service)
    result = await service.execute_prepared_run(context, run_id=run.id)
    assert result.status == ("NEEDS_ATTENTION" if mode == "timeout" else "SUCCEEDED"), result
    assert provider.workers == 2
    assert provider.calls == (3 if mode == "timeout" else 4)
    assert result.total_cost_amount == (
        Decimal("0.08") if with_ledger or mode == "success" else None
    )
    if mode == "timeout":
        assert result.failure_code == "UNKNOWN_OUTCOME" and result.final_output is None
    else:
        assert result.total_tokens == 44
    async with db_factory() as session:
        stored = await session.get(AgentRun, run.id)
        await session.refresh(stored, ["subtask_checkpoints"])
        assert stored.execution_owner is None and stored.execution_lease_expires_at is None
        checkpoint = stored.subtask_checkpoints
        if mode == "timeout":
            children = list(checkpoint["results"].values())
            assert len(children) == 2
            assert {child["receipts"][0]["worker_slot"] for child in children} == {0, 1}
            for child in children:
                assert child["trace"]["unknown"]
                (receipt,) = child["receipts"]
                assert receipt["attempt_status"] == "UNKNOWN"
                assert receipt["dispatch_uncertain"] is True
        else:
            assert checkpoint is None
        assert (
            stored.status == result.status and stored.total_cost_amount == result.total_cost_amount
        )
        finish = (
            await session.scalars(
                select(RunStep).where(RunStep.agent_run_id == run.id, RunStep.kind == "FINISH")
            )
        ).one()
        assert finish.status == result.status
        statuses = (
            await session.scalars(
                select(RunBudgetAttempt.status).where(RunBudgetAttempt.run_id == run.id)
            )
        ).all()
        assert statuses.count("UNKNOWN_OUTCOME") == (2 if with_ledger and mode == "timeout" else 0)
        assert len(statuses) == (provider.calls if with_ledger else 0)
    calls = provider.calls
    duplicate = await service.execute_prepared_run(context, run_id=run.id)
    assert duplicate == result
    assert provider.calls == calls
    async with db_factory() as session:
        assert (
            await session.scalar(select(AgentRun.subtask_checkpoints).where(AgentRun.id == run.id))
            == checkpoint
        )


def _lost_owner(context, run_id, in_flight):
    from packages.agent_runtime.adapters.langgraph import configure_windows_asyncio_policy
    from packages.agent_runtime.research_checkpoint import ResearchCheckpoint

    async def execute():
        _, factory = create_database(_async_database_url(TEST_DATABASE_URL))
        provider = Provider("crash" if in_flight else "success")
        service = _service(factory, provider)
        save = ResearchCheckpoint.save

        async def crash_after_sibling(self, slot, trace, sessions, charged):
            if in_flight or slot == 0:
                await save(self, slot, trace, sessions, charged)
                provider.committed.set()
                return
            await provider.committed.wait()
            os._exit(81)

        ResearchCheckpoint.save = crash_after_sibling
        await service.execute_prepared_run(context, run_id=run_id)

    configure_windows_asyncio_policy()
    asyncio.run(execute())


@pytest.mark.parametrize("in_flight", [False, True])
async def test_production_lease_expiry_fences_dead_owner(db_factory, in_flight):
    provider = Provider("success")
    service = _service(db_factory, provider)
    context, run = await _prepare(db_factory, service)
    process = multiprocessing.get_context("spawn").Process(
        target=_lost_owner, args=(context, run.id, in_flight)
    )
    process.start()
    try:
        await asyncio.to_thread(process.join, 60)
        assert process.exitcode == 81
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()
    assert (await service.execute_prepared_run(context, run_id=run.id)).status == "RUNNING"
    async with db_factory.begin() as session:
        stored = await session.get(AgentRun, run.id)
        assert stored.execution_owner
        await session.execute(
            update(AgentRun)
            .where(AgentRun.id == run.id)
            .values(execution_lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    for _ in range(2):
        result = await service.execute_prepared_run(context, run_id=run.id)
        assert (
            result.status == "NEEDS_ATTENTION"
            and result.failure_code == "RUN_EXECUTION_LEASE_EXPIRED"
        )
        assert result.final_output is None and provider.calls == 0
    async with db_factory() as session:
        stored = await session.get(AgentRun, run.id)
        assert stored.execution_owner is None and stored.execution_lease_expires_at is None
        await session.refresh(stored, ["subtask_checkpoints"])
        slots = list(stored.subtask_checkpoints["results"].values())
        assert len(slots) == 2 and sum(bool(x["trace"].get("unknown")) for x in slots) == 1
        statuses = (
            await session.scalars(
                select(RunBudgetAttempt.status).where(RunBudgetAttempt.run_id == run.id)
            )
        ).all()
        assert statuses == ["RESERVED"] * 3
        events = (
            await session.scalars(
                select(AgentRunEvent.event_type).where(AgentRunEvent.agent_run_id == run.id)
            )
        ).all()
        assert events.count("run.failed") == 1
        assert result.model_step_count == result.tool_call_count == 1
        assert result.total_cost_amount == stored.total_cost_amount
        if in_flight:
            assert stored.total_cost_amount == Decimal("0.07") and stored.cost_is_estimate
            assert result.total_tokens is stored.total_tokens is None
        else:
            assert stored.total_cost_amount == Decimal("0.06")
            assert result.total_tokens == stored.total_tokens == 33


async def test_late_worker_cannot_replace_lease_terminal_or_clear_receipts(db_factory):
    class LateProvider(Provider):
        async def complete(self, profile, credential, request):
            response = await super().complete(profile, credential, request)
            if self.workers:
                if self.workers == 2:
                    self.committed.set()
                await release.wait()
            return response

    release = asyncio.Event()
    provider = LateProvider("success")
    service = _service(db_factory, provider)
    context, run = await _prepare(db_factory, service)
    worker = asyncio.create_task(service.execute_prepared_run(context, run_id=run.id))
    try:
        await asyncio.wait_for(provider.committed.wait(), 8)
        async with db_factory.begin() as session:
            await session.execute(
                update(AgentRun)
                .where(AgentRun.id == run.id)
                .values(execution_lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
            )
        fenced = await service.execute_prepared_run(context, run_id=run.id)
        assert fenced.failure_code == "RUN_EXECUTION_LEASE_EXPIRED"
    finally:
        release.set()
        late = await asyncio.wait_for(worker, 8)
    assert provider.calls == 3
    assert late == fenced
    async with db_factory() as session:
        assert await session.scalar(
            select(AgentRun.subtask_checkpoints).where(AgentRun.id == run.id)
        )
        events = (
            await session.scalars(
                select(AgentRunEvent.event_type).where(AgentRunEvent.agent_run_id == run.id)
            )
        ).all()
        assert events == ["run.failed"]


@pytest.mark.parametrize("with_ledger", [False, True])
async def test_parent_wall_timeout_cannot_hide_unconfirmed_workers(
    db_factory, with_ledger, monkeypatch
):
    from packages.agent_runtime import runtime_graph

    class GraphTimers:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        def timeout(self, remaining):
            self.deadline = asyncio.timeout(remaining)
            return self.deadline

    # Capture only the parent graph's real timer, leaving gateway and PG timers alone.
    timers = GraphTimers()
    monkeypatch.setattr(runtime_graph, "asyncio", timers)
    dispatched = asyncio.Barrier(2)

    class Blocked(Provider):
        async def complete(self, profile, credential, request):
            response = await super().complete(profile, credential, request)
            if self.workers:
                # Both workers have crossed the durable dispatch boundary. Expire the
                # parent on the next loop turn while both calls are still unanswered.
                if await dispatched.wait() == 1:
                    timers.deadline.reschedule(asyncio.get_running_loop().time())
                    self.committed.set()
                await asyncio.Event().wait()
            return response

    provider = Blocked("success")
    service = _service(db_factory, provider)
    if not with_ledger:
        service.model_attempt_budget_factory = None
    # The configured limit is only a watchdog for a missing dispatch on a slow CI host.
    context, run = await _prepare(db_factory, service, wall_limit=30)
    result = await service.execute_prepared_run(context, run_id=run.id)
    assert provider.calls == 3 and provider.workers == 2
    assert provider.committed.is_set() and timers.deadline.expired()
    assert result.status == "NEEDS_ATTENTION", result
    assert result.failure_code == "UNKNOWN_OUTCOME"
    assert result.final_output is None
    assert result.total_cost_amount == (Decimal("0.08") if with_ledger else None)
    assert result.total_tokens is None
    async with db_factory() as session:
        statuses = (
            await session.scalars(
                select(RunBudgetAttempt.status).where(RunBudgetAttempt.run_id == run.id)
            )
        ).all()
        assert statuses.count("UNKNOWN_OUTCOME") == (2 if with_ledger else 0)
