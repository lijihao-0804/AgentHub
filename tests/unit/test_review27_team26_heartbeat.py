"""Review 27, group 26: lease-only regression checks with no provider or broker."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DisconnectionError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from apps.worker.tasks.evaluation import WorkerExperimentRunner
from packages.evaluation import runner
from packages.evaluation.runner import ExperimentRunner

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("kind", [ExperimentRunner, WorkerExperimentRunner])
@pytest.mark.parametrize(
    "change", ["healthy", "pool", "disconnect", "taken", "cancel", "expires", "expired"]
)
async def test_renewal_locks_before_sampling_and_rechecks_every_attempt(monkeypatch, kind, change):
    assert kind._renew is ExperimentRunner._renew
    assert kind._heartbeat_loop is ExperimentRunner._heartbeat_loop
    run_id = uuid4()
    now = datetime(2026, 12, 27, tzinfo=UTC)
    expiry = now + timedelta(seconds=1)
    calls = []
    engine = create_engine("sqlite://")
    with engine.connect() as db:
        sql = db.exec_driver_sql
        sql(
            "CREATE TABLE evaluation_experiment_runs (id, status, lease_owner, lease_generation, "
            "lease_expires_at DATETIME, heartbeat_at DATETIME)"
        )
        sql(
            "INSERT INTO evaluation_experiment_runs VALUES (?, 'RUNNING', 'old', 5, ?, NULL)",
            (run_id.hex, expiry.isoformat(" ")),
        )
        db.commit()

        async def lock(statement):
            assert "FOR UPDATE" in str(statement.compile(dialect=postgresql.dialect()))
            calls.append("lock")
            if change in {"pool", "taken", "cancel"} and calls.count("lock") == 1:
                raise PoolTimeout()
            return db.scalar(statement)

        def read_clock():
            assert calls[-1] == "lock"
            calls.append("clock")
            if change == "expires":
                return expiry
            if change == "expired":
                return expiry + timedelta(seconds=10)
            return now

        async def write(statement):
            calls.append("write")
            if change == "disconnect" and calls.count("write") == 1:
                raise DisconnectionError()
            return db.execute(statement)

        @asynccontextmanager
        async def factory():
            calls.append("open")
            try:
                yield SimpleNamespace(
                    scalar=lock, execute=write, commit=AsyncMock(side_effect=db.commit)
                )
            finally:
                db.rollback()
                calls.append("close")

        async def backoff(delay):
            assert calls[-1] == "close" and delay == 0.1
            if change == "taken":
                sql("UPDATE evaluation_experiment_runs SET lease_generation=6")
            elif change == "cancel":
                sql("UPDATE evaluation_experiment_runs SET status='CANCEL_REQUESTED'")
            db.commit()
            calls.append("backoff")

        monkeypatch.setattr(runner, "_now", read_clock)
        monkeypatch.setattr(runner.asyncio, "sleep", backoff)
        renewed = await kind(factory)._renew(
            run_id=run_id, owner="old", generation=5, lease_seconds=30
        )
        expected = change in {"healthy", "pool", "disconnect"}
        assert renewed is expected
        assert (
            calls.count("open")
            == calls.count("close")
            == (2 if change in {"pool", "taken", "cancel", "disconnect"} else 1)
        )
        assert calls.count("write") == (
            0 if change in {"taken", "cancel"} else 2 if change == "disconnect" else 1
        )
        stored = sql("SELECT heartbeat_at, lease_expires_at FROM evaluation_experiment_runs").one()
        if expected:
            assert datetime.fromisoformat(stored[0]) == now.replace(tzinfo=None)
            assert datetime.fromisoformat(stored[1]) == (now + timedelta(seconds=30)).replace(
                tzinfo=None
            )
        else:
            assert stored[0] is None and stored[1] == expiry.isoformat(" ")
    engine.dispose()


@pytest.mark.parametrize(
    "fault", ["cancel", "permanent", "twice", "missing_generation", "missing_owner"]
)
async def test_loop_stops_safely_without_repeating_case_work(monkeypatch, fault):
    driver = Mock()
    attempts = []
    execution = Mock()

    @asynccontextmanager
    async def factory():
        attempts.append("start")
        if fault == "permanent":
            raise SQLAlchemyError("unavailable")
        yield SimpleNamespace(scalar=AsyncMock(side_effect=PoolTimeout()))

    async def pause(delay):
        if delay == 0.1 and fault == "cancel":
            raise asyncio.CancelledError

    monkeypatch.setattr(runner.asyncio, "sleep", pause)
    monitor = ExperimentRunner(factory, driver=driver)._heartbeat_loop(
        run_id=uuid4(),
        owner="" if fault == "missing_owner" else "worker",
        generation=None if fault == "missing_generation" else 3,
        settings=SimpleNamespace(
            evaluation_runner_lease_seconds=5, evaluation_runner_heartbeat_seconds=1
        ),
        execution_task=execution,
    )
    if fault == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await monitor
        execution.cancel.assert_not_called()
    else:
        assert await monitor == "EVALUATION_LEASE_LOST"
        execution.cancel.assert_called_once()
    assert len(attempts) == {"twice": 2, "cancel": 1, "permanent": 1}.get(fault, 0)
    assert not driver.mock_calls


async def test_monitor_deadline_interrupts_blocked_checkout_without_cancelling_caller(monkeypatch):
    monitor = ExperimentRunner(Mock())
    entered = asyncio.Event()

    async def blocked(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(monitor, "_renew", blocked)
    result = await monitor._heartbeat_loop(
        run_id=uuid4(),
        owner="worker",
        generation=1,
        settings=SimpleNamespace(
            evaluation_runner_heartbeat_seconds=0.001, evaluation_runner_lease_seconds=0.011
        ),
        execution_task=asyncio.current_task(),
    )
    assert entered.is_set() and result == "EVALUATION_LEASE_LOST"
    assert not asyncio.current_task().cancelling()
