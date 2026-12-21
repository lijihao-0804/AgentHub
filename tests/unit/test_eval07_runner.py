import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from packages.evaluation.drivers import CaseExecutionObservation, PreparedCaseExecution
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentRunStatus,
)
from packages.evaluation.runner import (
    ExperimentRunner,
    _parse_run_execution_policy,
)


def test_eval07_runner_policy_keeps_legacy_defaults() -> None:
    policy = _parse_run_execution_policy({}, settings=SimpleNamespace())

    assert policy.max_concurrency == 1
    assert policy.case_timeout_seconds is None
    assert policy.max_cost_amount is None
    assert policy.max_tokens is None
    assert policy.max_wall_seconds is None


def test_eval07_runner_policy_rejects_unbounded_or_invalid_values() -> None:
    with pytest.raises(ValueError, match="max_concurrency"):
        _parse_run_execution_policy({"max_concurrency": 0}, settings=SimpleNamespace())
    with pytest.raises(ValueError, match="max_tokens"):
        _parse_run_execution_policy({"max_tokens": -1}, settings=SimpleNamespace())
    with pytest.raises(ValueError, match="max_cost_amount"):
        _parse_run_execution_policy({"max_cost_amount": "NaN"}, settings=SimpleNamespace())


def test_eval07_budget_reason_uses_inclusive_run_limits() -> None:
    policy = _parse_run_execution_policy(
        {
            "max_cost_amount": "1.25",
            "max_tokens": 100,
            "max_wall_seconds": 10,
        },
        settings=SimpleNamespace(),
    )
    now = datetime.now(UTC)

    assert ExperimentRunner._budget_reason(
        policy, started_at=now, cost=policy.max_cost_amount, tokens=0, now=now
    )
    assert ExperimentRunner._budget_reason(policy, started_at=now, cost=0, tokens=100, now=now)
    assert ExperimentRunner._budget_reason(
        policy,
        started_at=now - timedelta(seconds=10),
        cost=0,
        tokens=0,
        now=now,
    )


@pytest.mark.asyncio
async def test_eval07_fail_run_requires_an_active_lease() -> None:
    session = _RecordingSession()
    runner = ExperimentRunner(_SessionFactory(session))

    await runner._fail_run(
        session,
        run_id=uuid4(),
        owner="worker",
        generation=4,
        failure_code="BUDGET",
        safe_message="budget exceeded",
    )

    assert "lease_expires_at" in str(session.statements[0])


class _SessionContext:
    def __init__(self, session) -> None:
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *args):
        return False


class _SessionFactory:
    def __init__(self, session) -> None:
        self.session = session

    def __call__(self):
        return _SessionContext(self.session)


class _ScalarSession:
    def __init__(self, value) -> None:
        self.value = value

    async def scalar(self, query):
        return self.value


class _RecordingSession:
    def __init__(self, *, rowcount: int = 0) -> None:
        self.rowcount = rowcount
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(rowcount=self.rowcount)

    async def commit(self):
        return None


class _CancellationAwareSession:
    def __init__(self, run) -> None:
        self.run = run
        self.return_status_only = False

    async def scalar(self, query):
        raw_columns = getattr(query, "_raw_columns", ())
        if self.return_status_only and raw_columns and "status" in str(raw_columns[0]):
            return self.run.status
        return self.run


@pytest.mark.asyncio
async def test_eval07_runner_executes_cases_with_bounded_concurrency(monkeypatch) -> None:
    run_id = uuid4()
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=run_id,
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        status=EvaluationExperimentRunStatus.RUNNING,
        lease_owner="worker",
        lease_generation=3,
        lease_expires_at=now + timedelta(minutes=5),
        started_at=now,
        attempt_count=1,
        budget_policy={"max_concurrency": 2},
        category="TEST",
    )
    session = _ScalarSession(run)
    cases = [
        SimpleNamespace(
            id=uuid4(),
            experiment_variant_id=uuid4(),
            dataset_item_id=uuid4(),
            repetition_index=0,
        )
        for _ in range(4)
    ]
    active: set = set()
    max_active = 0
    completed = []
    finished = []

    async def no_op(*args, **kwargs):
        return None

    async def claim_case(session, **kwargs):
        if not cases:
            return None
        case = cases.pop(0)
        active.add(case.id)
        return case

    async def progress(session, **kwargs):
        return SimpleNamespace(pending=len(cases), running=len(active))

    async def prepare_driver(**kwargs):
        async def execute():
            nonlocal max_active
            max_active = max(max_active, len(active))
            await asyncio.sleep(0.01)
            return CaseExecutionObservation(observation={})

        return PreparedCaseExecution(agent_run_id=None, execute=execute)

    async def complete_case(session, *, case_id, **kwargs):
        active.remove(case_id)
        completed.append(case_id)
        return True

    async def finish_run(session, **kwargs):
        finished.append(True)
        return True

    runner = ExperimentRunner(_SessionFactory(session))
    monkeypatch.setattr(runner, "prepare_run", no_op)
    monkeypatch.setattr(runner, "claim_run", lambda *args, **kwargs: _true_async())
    monkeypatch.setattr(runner, "recover_inflight_cases", no_op)
    monkeypatch.setattr(runner, "_validate_execution_plan", no_op)
    monkeypatch.setattr(runner, "_heartbeat_loop", no_op)
    monkeypatch.setattr(runner, "_run_usage", lambda *args, **kwargs: _usage_async())
    monkeypatch.setattr(runner, "claim_case", claim_case)
    monkeypatch.setattr(runner, "progress", progress)
    monkeypatch.setattr(runner, "_prepare_driver", prepare_driver)
    monkeypatch.setattr(runner, "complete_case", complete_case)
    monkeypatch.setattr(runner, "_finish_run", finish_run)

    await runner.execute(
        run_id=run_id,
        owner="worker",
        settings=SimpleNamespace(
            evaluation_runner_lease_seconds=300,
            evaluation_runner_heartbeat_seconds=30,
        ),
    )

    assert len(completed) == 4
    assert max_active == 2
    assert len(finished) == 1


@pytest.mark.asyncio
async def test_eval07_runner_hard_timeout_fails_the_case(monkeypatch) -> None:
    run_id = uuid4()
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=run_id,
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        status=EvaluationExperimentRunStatus.RUNNING,
        lease_owner="worker",
        lease_generation=1,
        lease_expires_at=now + timedelta(minutes=5),
        started_at=now,
        attempt_count=1,
        budget_policy={"case_timeout_seconds": 0.01},
        category="TEST",
    )
    session = _ScalarSession(run)
    case = SimpleNamespace(
        id=uuid4(),
        experiment_variant_id=uuid4(),
        dataset_item_id=uuid4(),
        repetition_index=0,
    )
    remaining = [case]
    active: set = set()
    failures = []
    finished = []

    async def no_op(*args, **kwargs):
        return None

    async def claim_case(session, **kwargs):
        if not remaining:
            return None
        active.add(case.id)
        return remaining.pop()

    async def progress(session, **kwargs):
        return SimpleNamespace(pending=len(remaining), running=len(active))

    async def prepare_driver(**kwargs):
        async def execute():
            await asyncio.sleep(1)
            return CaseExecutionObservation(observation={})

        return PreparedCaseExecution(agent_run_id=None, execute=execute)

    async def fail_case(session, *, case_id, failure_code, **kwargs):
        active.remove(case_id)
        failures.append(failure_code)
        return True

    async def finish_run(session, **kwargs):
        finished.append(True)
        return True

    runner = ExperimentRunner(_SessionFactory(session))
    monkeypatch.setattr(runner, "prepare_run", no_op)
    monkeypatch.setattr(runner, "claim_run", lambda *args, **kwargs: _true_async())
    monkeypatch.setattr(runner, "recover_inflight_cases", no_op)
    monkeypatch.setattr(runner, "_validate_execution_plan", no_op)
    monkeypatch.setattr(runner, "_heartbeat_loop", no_op)
    monkeypatch.setattr(runner, "_run_usage", lambda *args, **kwargs: _usage_async())
    monkeypatch.setattr(runner, "claim_case", claim_case)
    monkeypatch.setattr(runner, "progress", progress)
    monkeypatch.setattr(runner, "_prepare_driver", prepare_driver)
    monkeypatch.setattr(runner, "fail_case", fail_case)
    monkeypatch.setattr(runner, "_finish_run", finish_run)

    await runner.execute(
        run_id=run_id,
        owner="worker",
        settings=SimpleNamespace(
            evaluation_runner_lease_seconds=300,
            evaluation_runner_heartbeat_seconds=30,
        ),
    )

    assert failures == ["EVALUATION_CASE_TIMEOUT"]
    assert finished == [True]


@pytest.mark.asyncio
async def test_eval07_cancel_request_cancels_active_workers(monkeypatch) -> None:
    run_id = uuid4()
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=run_id,
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        status=EvaluationExperimentRunStatus.RUNNING,
        lease_owner="worker",
        lease_generation=1,
        lease_expires_at=now + timedelta(minutes=5),
        started_at=now,
        attempt_count=1,
        budget_policy={"max_concurrency": 1},
        category="TEST",
    )
    session = _CancellationAwareSession(run)
    case = SimpleNamespace(
        id=uuid4(),
        experiment_variant_id=uuid4(),
        dataset_item_id=uuid4(),
        repetition_index=0,
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def no_op(*args, **kwargs):
        return None

    async def claim_case(session, **kwargs):
        if getattr(claim_case, "claimed", False):
            return None
        claim_case.claimed = True
        return case

    async def progress(session, **kwargs):
        return SimpleNamespace(pending=0, running=1)

    async def prepare_driver(**kwargs):
        async def execute():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        return PreparedCaseExecution(agent_run_id=None, execute=execute)

    runner = ExperimentRunner(_SessionFactory(session))
    monkeypatch.setattr(runner, "prepare_run", no_op)
    monkeypatch.setattr(runner, "claim_run", lambda *args, **kwargs: _true_async())
    monkeypatch.setattr(runner, "recover_inflight_cases", no_op)
    monkeypatch.setattr(runner, "_validate_execution_plan", no_op)
    monkeypatch.setattr(runner, "_heartbeat_loop", no_op)
    monkeypatch.setattr(runner, "_run_usage", lambda *args, **kwargs: _usage_async())
    monkeypatch.setattr(runner, "claim_case", claim_case)
    monkeypatch.setattr(runner, "progress", progress)
    monkeypatch.setattr(runner, "_prepare_driver", prepare_driver)
    monkeypatch.setattr(runner, "_finish_run", no_op)

    execution = asyncio.create_task(
        runner.execute(
            run_id=run_id,
            owner="worker",
            settings=SimpleNamespace(
                evaluation_runner_lease_seconds=300,
                evaluation_runner_heartbeat_seconds=0.01,
            ),
        )
    )
    await started.wait()
    run.status = EvaluationExperimentRunStatus.CANCEL_REQUESTED
    session.return_status_only = True
    await asyncio.wait_for(execution, timeout=1)

    assert cancelled.is_set()


async def _true_async() -> bool:
    return True


async def _usage_async() -> tuple[int, int]:
    raise AssertionError("Unmetered runs must not read usage")


def test_concurrency_cap():
    with pytest.raises(ValueError, match="max_concurrency"):
        _parse_run_execution_policy({"max_concurrency": 33}, settings=SimpleNamespace())


class _Database(_ScalarSession):
    """Run the actual fenced SQL against transaction-local in-memory tables."""

    def __init__(self, connection, run):
        super().__init__(run)
        self.connection = connection
        self.commits = 0
        self.reads = []
        self.case_rows = {}
        self.cases = EvaluationExperimentCaseResult.__tablename__
        self.runs = EvaluationExperimentRun.__tablename__
        connection.exec_driver_sql(f"""CREATE TABLE {self.runs} (
            id text, status text, lease_owner text, lease_generation integer,
            lease_expires_at datetime, completed_at datetime, heartbeat_at datetime,
            failure_code text, safe_failure_message text)""")
        connection.exec_driver_sql(f"""CREATE TABLE {self.cases} (
            id text primary key, experiment_run_id text, status text, lease_owner text,
            lease_generation integer, completed_at datetime, failure_code text,
            safe_failure_message text, total_tokens integer, cost_amount numeric,
            agent_run_id text, latency_ms integer, input_tokens integer, output_tokens integer,
            cached_tokens integer, cost_currency text DEFAULT 'CNY', observed_agent_status text,
            observed_agent_failure_code text, observation text)""")
        connection.exec_driver_sql(
            f"""INSERT INTO {self.runs}
            (id,status,lease_owner,lease_generation,lease_expires_at)
            VALUES (?, 'RUNNING', 'worker', 3, ?)""",
            (run.id.hex, run.lease_expires_at.isoformat(" ")),
        )
        connection.commit()

    def add(self, status="RUNNING", generation=3, cost=None, tokens=None):
        case = SimpleNamespace(
            id=uuid4(),
            workspace_id=self.value.workspace_id,
            experiment_variant_id=uuid4(),
            dataset_item_id=uuid4(),
            agent_run_id=None,
            repetition_index=0,
        )
        self.case_rows[case.id] = case
        self.connection.exec_driver_sql(
            f"""INSERT INTO {self.cases}
            (id,experiment_run_id,status,lease_owner,lease_generation,cost_amount,total_tokens)
            VALUES (?,?,?,'worker',?,?,?)""",
            (case.id.hex, self.value.id.hex, status, generation, cost, tokens),
        )
        self.connection.commit()
        return case

    def statuses(self):
        return list(
            self.connection.exec_driver_sql(
                f"SELECT status FROM {self.cases} ORDER BY rowid"
            ).scalars()
        )

    async def get(self, model, key, *, populate_existing):
        assert model is EvaluationExperimentCaseResult and populate_existing
        return self.case_rows[key]

    async def scalar(self, query):
        if self.value.status == EvaluationExperimentRunStatus.CANCEL_REQUESTED:
            if query.column_descriptions[0]["expr"] is EvaluationDatasetItem:
                return SimpleNamespace(category="KNOWLEDGE_QA")
            if "IS DISTINCT FROM" in str(query):
                return self.connection.scalar(query)
        return await super().scalar(query)

    async def execute(self, stmt):
        if stmt.is_select:
            self.reads.append(str(stmt))
        return self.connection.execute(stmt)

    async def flush(self):
        # Core statements in this harness are executed immediately.
        pass

    async def commit(self):
        self.commits += 1
        self.connection.commit()


@pytest.fixture
def harness(monkeypatch):
    now = datetime.now(UTC)
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        status=EvaluationExperimentRunStatus.RUNNING,
        lease_owner="worker",
        lease_generation=3,
        lease_expires_at=now + timedelta(minutes=5),
        started_at=now,
        attempt_count=1,
        budget_policy={},
        category="TEST",
    )
    settings = SimpleNamespace(
        evaluation_runner_heartbeat_seconds=0.01, evaluation_runner_lease_seconds=300
    )

    async def noop(*args, **kwargs):
        pass

    with create_engine("sqlite://").connect() as conn:
        db = _Database(conn, run)
        runner = ExperimentRunner(_SessionFactory(db))
        for method in (
            "prepare_run",
            "recover_inflight_cases",
            "_validate_execution_plan",
            "_heartbeat_loop",
        ):
            monkeypatch.setattr(runner, method, noop)
        monkeypatch.setattr(runner, "claim_run", lambda *args, **kwargs: _true_async())
        yield runner, db, lambda: runner.execute(run_id=run.id, owner="worker", settings=settings)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["wall", "caller", "cancel", "claim_error"])
async def test_stop_during_committed_claim_cleans_every_owned_case(harness, monkeypatch, stop):
    runner, db, execute = harness
    db.value.budget_policy = {"max_concurrency": 2}
    if stop == "wall":
        db.value.budget_policy["max_wall_seconds"] = 0.1
    db.add("PENDING")
    db.add("SUCCEEDED")
    db.add("SUCCEEDED" if stop == "cancel" else "RUNNING", generation=2)
    entered = asyncio.Event()
    claimed = []

    async def claim(*args, **kwargs):
        claimed.append(db.add())
        if len(claimed) == 2:
            entered.set()
            if stop == "claim_error":
                raise RuntimeError("connection lost after commit")
        await asyncio.Event().wait()

    monkeypatch.setattr(runner, "claim_case", claim)
    db.value.started_at = datetime.now(UTC)
    task = asyncio.create_task(execute())
    await asyncio.wait_for(entered.wait(), 1)
    if stop == "caller":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif stop == "claim_error":
        with pytest.raises(RuntimeError, match="after commit"):
            await task
    else:
        if stop == "cancel":
            db.value.status = EvaluationExperimentRunStatus.CANCEL_REQUESTED
        await asyncio.wait_for(task, 1)
    terminal = "CANCELLED" if stop == "cancel" else "FAILED"
    previous = "SUCCEEDED" if stop == "cancel" else "RUNNING"
    assert db.statuses() == [terminal, "SUCCEEDED", previous, terminal, terminal]
    assert db.commits == 1
    assert len(claimed) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prepare", "execute"])
async def test_suppressed_timeout_cannot_publish_or_refill(harness, monkeypatch, stage):
    runner, db, execute = harness
    db.value.budget_policy = {"case_timeout_seconds": 0.02}
    release = asyncio.Event()
    exited = asyncio.Event()
    attempts = []

    async def claim(*args, **kwargs):
        return db.add()

    async def resist():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
            exited.set()

    async def prepare(**kwargs):
        if stage == "prepare":
            await resist()

        async def drive():
            attempts.append(1)
            await resist()
            return CaseExecutionObservation(observation={})

        return PreparedCaseExecution(None, drive)

    monkeypatch.setattr(runner, "claim_case", claim)
    monkeypatch.setattr(runner, "_prepare_driver", prepare)
    try:
        await asyncio.wait_for(execute(), 1)
        assert db.statuses() == ["FAILED"]
        assert (
            db.connection.exec_driver_sql(f"SELECT failure_code FROM {db.runs}").scalar()
            == "EVALUATION_CASE_TIMEOUT"
        )
    finally:
        release.set()
        await asyncio.wait_for(exited.wait(), 1)
        await asyncio.sleep(0)
    assert attempts == ([] if stage == "prepare" else [1])
    assert db.statuses() == ["FAILED"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "cost", "tokens", "code"),
    [
        ({"max_cost_amount": "1"}, 0.75, None, "EVALUATION_RUN_MAX_COST_AMOUNT"),
        ({"max_tokens": 10}, None, 8, "EVALUATION_RUN_MAX_TOKENS"),
        ({"max_tokens": 10}, 1, None, "EVALUATION_RUN_TOKENS_UNKNOWN"),
        ({"max_cost_amount": "1"}, None, 1, "EVALUATION_RUN_COST_UNKNOWN"),
    ],
)
async def test_serial_budget_counts_failed_usage_and_stops_before_next_claim(
    harness, monkeypatch, policy, cost, tokens, code
):
    runner, db, execute = harness
    db.value.budget_policy = {"max_concurrency": 8, **policy}
    db.add("FAILED", cost=0.25, tokens=2)

    async def claim(*args, **kwargs):
        return db.add(cost=cost, tokens=tokens)

    async def prepare(**kwargs):
        await asyncio.sleep(0)
        raise RuntimeError("injected after billing")

    monkeypatch.setattr(runner, "claim_case", claim)
    monkeypatch.setattr(runner, "_prepare_driver", prepare)
    await asyncio.wait_for(execute(), 1)
    assert db.statuses() == ["FAILED", "FAILED"]
    assert db.connection.exec_driver_sql(f"SELECT failure_code FROM {db.runs}").scalar() == code
    assert len(db.reads) == 2
    assert ".id =" in db.reads[1]


@pytest.mark.asyncio
async def test_stale_generation_cannot_fail_parent_or_cases(harness):
    runner, db, _ = harness
    db.add()
    assert not await runner._fail_run(
        db,
        run_id=db.value.id,
        owner="worker",
        generation=2,
        failure_code="FAULT",
        safe_message="fault",
    )
    assert db.statuses() == ["RUNNING"]


@pytest.mark.asyncio
async def test_cleanup_child_write_failure_rolls_back_parent(harness, monkeypatch):
    runner, db, _ = harness
    db.add()
    original = db.execute

    async def fault(statement):
        result = await original(statement)
        if statement.table.name == db.cases:
            raise RuntimeError("lost child write")
        return result

    monkeypatch.setattr(db, "execute", fault)
    with pytest.raises(RuntimeError, match="child write"), db.connection.begin():
        await runner._fail_run(
            db,
            run_id=db.value.id,
            owner="worker",
            generation=3,
            failure_code="FAULT",
            safe_message="fault",
        )
    assert db.commits == 0
    assert db.connection.exec_driver_sql(f"SELECT status FROM {db.runs}").scalar() == "RUNNING"
    assert db.statuses() == ["RUNNING"]


@pytest.mark.asyncio
async def test_heartbeat_rejection_stops_active_driver_without_cancelling_caller(
    harness, monkeypatch
):
    runner, db, execute = harness
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def heartbeat(*args, **kwargs):
        await started.wait()
        return False

    async def claim(*args, **kwargs):
        return db.add()

    async def prepare(**kwargs):
        async def drive():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        return PreparedCaseExecution(None, drive)

    monkeypatch.setattr(runner, "_heartbeat_loop", ExperimentRunner._heartbeat_loop.__get__(runner))
    monkeypatch.setattr(runner, "heartbeat", heartbeat)
    monkeypatch.setattr(runner, "claim_case", claim)
    monkeypatch.setattr(runner, "_prepare_driver", prepare)
    await asyncio.wait_for(execute(), 1)
    assert stopped.is_set()
    assert db.statuses() == ["FAILED"]


@pytest.mark.asyncio
async def test_missing_recovered_usage_blocks_first_claim(harness, monkeypatch):
    runner, db, execute = harness
    db.value.budget_policy = {"max_tokens": 100}
    db.add("FAILED")
    db.add("PENDING")

    async def claim(*args, **kwargs):
        pytest.fail("Unknown prior usage must prevent admission")

    monkeypatch.setattr(runner, "claim_case", claim)
    await execute()
    assert db.statuses() == ["FAILED", "FAILED"]
    assert len(db.reads) == 1


@pytest.mark.asyncio
async def test_incomplete_billing_is_not_a_known_token_balance(harness):
    runner, db, _ = harness
    db.add("SUCCEEDED", tokens=42)
    db.connection.exec_driver_sql(
        f"UPDATE {db.cases} SET observation=?", ('{"aggregate_billing_complete":false}',)
    )
    assert await runner._run_usage(db, run_id=db.value.id) == (None, None)


@pytest.mark.asyncio
async def test_fence_loss_during_prepare_never_dispatches_or_replays(harness, monkeypatch):
    runner, db, execute = harness
    claims = []

    async def claim(*args, **kwargs):
        claims.append(db.add())
        return claims[-1]

    async def prepare(**kwargs):
        db.connection.exec_driver_sql(f"UPDATE {db.runs} SET lease_generation=4")
        db.connection.commit()

        async def drive():
            pytest.fail("stale driver dispatched")

        return PreparedCaseExecution(None, drive)

    monkeypatch.setattr(runner, "claim_case", claim)
    monkeypatch.setattr(runner, "_prepare_driver", prepare)

    async def scalar(query):
        if query.column_descriptions[0]["expr"] is EvaluationExperimentCaseResult.id:
            return db.connection.scalar(query)
        if "FOR UPDATE" in str(query):
            return None
        return db.value

    monkeypatch.setattr(db, "scalar", scalar)
    await asyncio.wait_for(execute(), 1)
    assert len(claims) == 1
    assert db.statuses() == ["RUNNING"]


@pytest.mark.asyncio
@pytest.mark.parametrize("complete,expected", [(True, 42), (False, None)])
async def test_token_coverage_does_not_invent_a_price(harness, monkeypatch, complete, expected):
    runner, db, _ = harness
    case = db.add()
    # No frozen price is available. Exercise the actual fenced UPDATE and both
    # the incremental and recovery reads, not a hand-written observation.
    monkeypatch.setattr(db, "scalar", AsyncMock(return_value=None))
    assert await runner.complete_case(
        db,
        case_id=case.id,
        run_id=db.value.id,
        owner="worker",
        generation=3,
        observation=CaseExecutionObservation(
            observation={"aggregate_tokens_complete": not complete},
            input_tokens=40,
            output_tokens=2,
            total_tokens=42,
            aggregate_tokens_complete=complete,
            aggregate_billing_complete=False,
        ),
    )
    for case_id in (None, case.id):
        assert await runner._run_usage(db, run_id=db.value.id, case_id=case_id) == (None, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["USD", None])
async def test_cost_budget_rejects_incompatible_currency_after_recovery(
    harness, monkeypatch, currency
):
    runner, db, execute = harness
    db.value.budget_policy = {"max_cost_amount": 100}
    db.add("SUCCEEDED", cost=1, tokens=2)
    db.connection.exec_driver_sql(f"UPDATE {db.cases} SET cost_currency='CNY'")

    async def claim(*args, **kwargs):
        assert len(db.statuses()) == 1, "dispatched after unknown cost"
        case = db.add(cost=1, tokens=3)
        db.connection.exec_driver_sql(
            f"UPDATE {db.cases} SET cost_currency=? WHERE id=?", (currency, case.id.hex)
        )
        return case

    monkeypatch.setattr(runner, "claim_case", claim)
    monkeypatch.setattr(runner, "_prepare_driver", AsyncMock(side_effect=RuntimeError()))
    await asyncio.wait_for(execute(), 1)
    assert db.connection.exec_driver_sql(f"SELECT failure_code FROM {db.runs}").scalar() == (
        "EVALUATION_RUN_COST_UNKNOWN"
    )
    assert await runner._run_usage(db, run_id=db.value.id) == (None, 5)


@pytest.mark.asyncio
async def test_case_deadline_covers_slow_fence_and_driver(harness, monkeypatch):
    runner, db, _ = harness
    entered, cancelled, delayed = [], [], []
    cases = [db.add() for _ in range(4)]

    async def active(session, run, case):
        if case in cases[2:]:
            delayed.append(case.id)
            await asyncio.Event().wait()
        return case.id

    async def prepare(*, case_identity, **kwargs):
        async def drive():
            entered.append(case_identity.case_id)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(case_identity.case_id)
                raise

        return PreparedCaseExecution(None, drive)

    monkeypatch.setattr(runner, "_active_case", active)
    monkeypatch.setattr(runner, "_prepare_driver", prepare)
    async with asyncio.timeout(2):
        for case in cases:
            with pytest.raises(TimeoutError):
                await runner._timed_case(db.value, case, 0.1)
    assert entered == cancelled == [case.id for case in cases[:2]]
    assert delayed == [case.id for case in cases[2:]]


@pytest.mark.asyncio
async def test_eval_trace_errors_do_not_log_driver_content(caplog):
    from packages.evaluation.runner import _safe_end_span, _safe_start_span

    private = "private-fixture-content"
    sink = AsyncMock()
    sink.start_span.side_effect = RuntimeError(private)
    assert await _safe_start_span(sink, "evaluation.case", {}) is None
    span = AsyncMock()
    span.end.side_effect = RuntimeError(private)
    await _safe_end_span(span, {}, status="error", failure_code="EVALUATION_CASE_FAILED")
    warnings = [record for record in caplog.records if record.name == "packages.evaluation.runner"]
    assert [record.getMessage() for record in warnings] == [
        "evaluation_trace_start_failed",
        "evaluation_trace_end_failed",
    ]
    assert all(record.exc_info is None for record in warnings)
    assert private not in caplog.text
