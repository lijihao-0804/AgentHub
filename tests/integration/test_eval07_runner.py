"""EVAL-07. Set AGENTHUB_EVAL07_DOCKER=1 to run against disposable local PG16."""

import asyncio
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partialmethod
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import select, update

from packages.core.config import settings
from packages.core.database import create_database
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import (
    EvaluationCaseResultStatus as CaseStatus,
)
from packages.evaluation.models import (
    EvaluationExperimentCaseResult as Case,
)
from packages.evaluation.models import (
    EvaluationExperimentRun as Run,
)
from packages.evaluation.models import (
    EvaluationExperimentRunStatus as RunStatus,
)
from packages.evaluation.runner import CaseExecutionObservation, ExperimentRunner
from tests.integration.test_m7c_experiment_runner import _CountingDriver, _ready_run, _seed

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.getenv("AGENTHUB_EVAL07_DOCKER") != "1",
        reason="Opt in with AGENTHUB_EVAL07_DOCKER=1 and a local postgres:16-alpine image",
    ),
]


def _docker(*args):
    # Never follow a remote Docker context or use an existing database URL.
    host = (
        "npipe:////./pipe/dockerDesktopLinuxEngine"
        if sys.platform == "win32"
        else "unix:///var/run/docker.sock"
    )
    return subprocess.check_output(["docker", "--host", host, *args], text=True).strip()


@pytest.fixture(scope="module")
def isolated_pg():
    name = f"eval07_test_{uuid4().hex}"
    password = uuid4().hex
    container = _docker(
        "run",
        "--pull=never",
        "--rm",
        "-d",
        "--tmpfs",
        "/var/lib/postgresql/data",
        "-p",
        "127.0.0.1::5432",
        "-e",
        f"POSTGRES_DB={name}",
        "-e",
        f"POSTGRES_PASSWORD={password}",
        "postgres:16-alpine",
    )
    try:
        binding = _docker("port", container, "5432/tcp")
        host, port = binding.split(":")
        if host != "127.0.0.1" or int(port) == 5432:
            pytest.fail("Expected a dedicated loopback port")
        for _ in range(100):
            try:
                _docker("exec", container, "pg_isready", "-h", host, "-U", "postgres", "-d", name)
                break
            except subprocess.CalledProcessError:
                time.sleep(0.2)
        else:
            pytest.fail("Disposable PostgreSQL did not start")
        url = f"postgresql+asyncpg://postgres:{password}@{host}:{port}/{name}"
        config = settings.Settings(_env_file=None, testing=True, database_url=url)
        # migrations/env.py imports get_settings independently of the async factory.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(settings, "get_settings", lambda: config)
            command.upgrade(Config("alembic.ini"), "head")
        yield config
    finally:
        _docker("stop", "-t", "2", container)


@pytest_asyncio.fixture
async def db(isolated_pg):
    engine, factory = create_database(isolated_pg.database_url)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _plan(db, **policy):
    # Supply policy before finalization so the frozen plan and run agree.
    async with db() as session:
        base = await _seed(session, label=f"eval07-{uuid4().hex}")
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(
                ExperimentService,
                "create_experiment",
                partialmethod(ExperimentService.create_experiment, budget_policy=policy),
            )
            run = await _ready_run(session, base)
        return run.id


async def _snapshot(db, run_id):
    async with db() as session:
        run = await session.get(Run, run_id)
        cases = list(await session.scalars(select(Case).where(Case.experiment_run_id == run_id)))
        assert len(cases) == 4
        return run, cases


@pytest.mark.parametrize("stale", ["expired", "generation"])
async def test_active_lease_fences_writes(db, stale):
    run_id = await _plan(db)
    runner = ExperimentRunner(db, driver=_CountingDriver())
    claim = dict(run_id=run_id, owner="worker", lease_seconds=60)
    async with db() as session:
        await runner.prepare_run(session, run_id=run_id)
        assert await runner.claim_run(session, **claim)
        generation = await session.scalar(select(Run.lease_generation).where(Run.id == run_id))
        fence = dict(run_id=run_id, owner="worker", generation=generation)
        case = await runner.claim_case(session, **fence)
        case_id = case.id
        assert await runner.heartbeat(session, lease_seconds=60, **fence)
        await session.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()
        if stale == "generation":
            assert await runner.claim_run(session, **claim)
        assert not await runner.heartbeat(session, lease_seconds=60, **fence)
        assert await runner.claim_case(session, **fence) is None
        assert not await runner.complete_case(
            session, case_id=case_id, observation=CaseExecutionObservation(observation={}), **fence
        )
        failure = dict(failure_code="STALE", safe_message="stale worker")
        assert not await runner.fail_case(session, case_id=case_id, **failure, **fence)
        assert not await runner._fail_run(session, **failure, **fence)
    run, cases = await _snapshot(db, run_id)
    assert run.status == RunStatus.RUNNING
    assert run.lease_generation == generation + (stale == "generation")
    assert [c.id for c in cases if c.status == CaseStatus.RUNNING] == [case_id]
    assert sum(c.status == CaseStatus.PENDING for c in cases) == 3


class _Gate(_CountingDriver):
    def __init__(self, target=1):
        super().__init__()
        self.target = target
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.active = self.peak = self.started = self.interrupted = 0
        self.interrupted_at = []

    async def execute(self, **kwargs):
        self.started += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        if self.active == self.target:
            self.entered.set()
        try:
            await self.release.wait()
            return await super().execute(None, **kwargs)
        except asyncio.CancelledError:
            self.interrupted_at.append(asyncio.get_running_loop().time())
            self.interrupted += 1
            raise
        finally:
            self.active -= 1


async def _execute(runner, run_id, config):
    async with asyncio.timeout(20):
        await runner.execute(run_id=run_id, owner="worker", settings=config)


@pytest.mark.parametrize("phase", ["claim", "prepare", "execute"])
async def test_cancel_during_active_case(db, isolated_pg, monkeypatch, phase):
    run_id = await _plan(db)
    driver = _Gate()
    runner = ExperimentRunner(
        db, driver=driver, build_identity_provider=StaticBuildIdentityProvider("1" * 40)
    )
    if phase != "execute":
        claim = runner.claim_case

        async def pause(*args, **kwargs):
            if phase == "claim":
                # Leave a committed RUNNING row before the worker receives its identity.
                await claim(*args, **kwargs)
            driver.entered.set()
            try:
                await asyncio.wait_for(driver.release.wait(), 12)
            except asyncio.CancelledError:
                driver.interrupted += 1
                raise

        if phase == "claim":
            monkeypatch.setattr(runner, "claim_case", pause)
        else:
            monkeypatch.setattr(driver, "prepare", pause, raising=False)

    async with asyncio.TaskGroup() as group:
        group.create_task(_execute(runner, run_id, isolated_pg))
        async with asyncio.timeout(10):
            await driver.entered.wait()
            _, cases = await _snapshot(db, run_id)
            assert sum(c.status == CaseStatus.RUNNING for c in cases) == 1
            async with db() as session:
                assert await runner.cancel(session, run_id=run_id)
    assert driver.interrupted == 1
    assert driver.started == int(phase == "execute")
    run, cases = await _snapshot(db, run_id)
    assert run.status == RunStatus.CANCELLED
    assert run.completed_at and run.lease_owner is None
    assert all(c.status == CaseStatus.CANCELLED and c.completed_at for c in cases)


async def test_bounded_concurrent_claims(db, isolated_pg):
    run_id = await _plan(db, max_concurrency=2)
    driver = _Gate(target=2)
    async with asyncio.TaskGroup() as group:
        group.create_task(
            _execute(
                ExperimentRunner(
                    db, driver=driver, build_identity_provider=StaticBuildIdentityProvider("1" * 40)
                ),
                run_id,
                isolated_pg,
            )
        )
        await asyncio.wait_for(driver.entered.wait(), 10)
        _, cases = await _snapshot(db, run_id)
        assert sum(c.status == CaseStatus.RUNNING for c in cases) == 2
        driver.release.set()
    assert driver.peak == 2
    assert len({(v, i) for v, i, _ in driver.calls}) == driver.started == 4
    run, cases = await _snapshot(db, run_id)
    assert run.status == RunStatus.SUCCEEDED
    assert all(c.status == CaseStatus.SUCCEEDED for c in cases)


@pytest.mark.parametrize(
    ("policy", "code", "count"),
    [
        # Include the real PostgreSQL reads and lease checks before driver entry.
        # The 100 ms mixed pre-dispatch/execute path is covered without DB jitter
        # in test_case_deadline_covers_slow_fence_and_driver.
        ({"case_timeout_seconds": 1}, "EVALUATION_CASE_TIMEOUT", 4),
        ({"max_wall_seconds": 2}, "EVALUATION_RUN_MAX_WALL_SECONDS", 1),
    ],
)
async def test_timeout_interrupts_driver(db, isolated_pg, policy, code, count, monkeypatch):
    run_id = await _plan(db, **policy)
    driver = _Gate()
    runner = ExperimentRunner(
        db, driver=driver, build_identity_provider=StaticBuildIdentityProvider("1" * 40)
    )
    timed_case = runner._timed_case
    started = []

    async def record_start(*args, **kwargs):
        started.append(asyncio.get_running_loop().time())
        return await timed_case(*args, **kwargs)

    monkeypatch.setattr(runner, "_timed_case", record_start)
    await _execute(runner, run_id, isolated_pg)
    assert driver.started == driver.interrupted == count
    assert driver.active == 0
    run, cases = await _snapshot(db, run_id)
    assert run.status == RunStatus.FAILED and run.lease_owner is None
    if "max_wall_seconds" in policy:
        assert run.failure_code == code
    assert all(c.status == CaseStatus.FAILED and c.failure_code == code for c in cases)
    if "case_timeout_seconds" in policy:
        # Claims and terminal writes carry UTC audit timestamps. The timeout
        # starts after claim commit and uses the event loop's monotonic clock.
        assert all(c.started_at and c.completed_at for c in cases)
        assert len(started) == count
        for start, interrupted in zip(started, driver.interrupted_at, strict=True):
            assert interrupted >= start + policy["case_timeout_seconds"]


@pytest.mark.parametrize(
    ("policy", "code"),
    [
        ({"max_tokens": 150}, "EVALUATION_RUN_MAX_TOKENS"),
        ({"max_cost_amount": "0.00002000"}, "EVALUATION_RUN_MAX_COST_AMOUNT"),
    ],
)
async def test_budget_stops_at_first_persisted_limit(db, isolated_pg, policy, code):
    run_id = await _plan(db, max_concurrency=3, **policy)
    driver = _CountingDriver()
    await _execute(
        ExperimentRunner(
            db, driver=driver, build_identity_provider=StaticBuildIdentityProvider("1" * 40)
        ),
        run_id,
        isolated_pg,
    )
    run, cases = await _snapshot(db, run_id)
    assert len(driver.calls) == 1
    assert run.status == RunStatus.FAILED and run.failure_code == code
    [billed] = [c for c in cases if c.status == CaseStatus.SUCCEEDED]
    assert billed.total_tokens == 150 and billed.cost_amount == Decimal("0.00002000")
    assert (
        sum(
            c.status == CaseStatus.FAILED and c.failure_code == code and c.started_at is None
            for c in cases
        )
        == 3
    )


async def test_cancel_after_crash_requeue_reconciles_inflight(db, isolated_pg):
    from unittest.mock import AsyncMock

    from packages.evaluation.runner import reconcile_experiment_runs

    run_id = await _plan(db)
    runner = ExperimentRunner(db)
    async with db() as session:
        await runner.prepare_run(session, run_id=run_id)
        assert await runner.claim_run(session, run_id=run_id, owner="lost", lease_seconds=60)
        assert await runner.claim_case(session, run_id=run_id, owner="lost")
        await session.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()
    queue = AsyncMock()
    assert run_id in await reconcile_experiment_runs(db, queue=queue, settings=isolated_pg)
    async with db() as session:
        assert await runner.cancel(session, run_id=run_id)
    await reconcile_experiment_runs(db, queue=queue, settings=isolated_pg)
    run, cases = await _snapshot(db, run_id)
    assert run.status == RunStatus.CANCELLED
    assert all(case.status == CaseStatus.CANCELLED for case in cases)


@pytest.mark.parametrize("field", ["status", "schema_version"])
async def test_worker_rechecks_dataset_before_dispatch(db, field):
    from sqlalchemy.orm.attributes import set_committed_value

    from packages.core.errors.exceptions import AgentHubError
    from packages.evaluation.models import EvaluationDatasetVersion

    run_id = await _plan(db)
    runner = ExperimentRunner(db, build_identity_provider=StaticBuildIdentityProvider("1" * 40))
    async with db() as session:
        await runner._validate_execution_plan(session, run_id=run_id)
        run = await session.get(Run, run_id)
        version = await session.get(EvaluationDatasetVersion, run.dataset_version_id)
        # Simulate an inconsistent read without modifying an immutable published row.
        set_committed_value(
            version, field, "DRAFT" if field == "status" else version.schema_version + 1
        )
        with pytest.raises(AgentHubError) as raised:
            await runner._validate_execution_plan(session, run_id=run_id)
        assert raised.value.code == "EXPERIMENT_REPRODUCIBILITY_VIOLATION"
