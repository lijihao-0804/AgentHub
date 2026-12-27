"""Offline boundary tests for terminal observation and rescore delivery."""

from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from apps.api.routes import evaluation_v2 as routes
from apps.worker.tasks import evaluation_scoring as tasks
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.online import terminal
from packages.evaluation.online.scoring import score_online_observation
from packages.evaluation.scoring import dispatch as jobs


def fixture():
    row = EvaluationScoringRun(
        id=uuid4(),
        workspace_id=uuid4(),
        state="PENDING",
        metrics_snapshot={},
        revision=1,
        evidence_snapshot_hash="abc",
    )
    session = MagicMock(
        scalar=AsyncMock(return_value=row),
        commit=AsyncMock(),
        scalars=AsyncMock(),
        execute=AsyncMock(),
    )
    return row, session


@pytest.mark.asyncio
async def test_dispatch_commit_replay_poll_and_permissions():
    row, session = fixture()
    broker = Mock()
    commits = []
    broker.send_task.side_effect = lambda *a, **kw: commits.append(session.commit.await_count)
    request = NS(app=NS(state=NS(scoring_broker=broker)))
    read = NS(permissions={"evaluation_read"})
    manage = NS(permissions={"evaluation_manage"})
    with pytest.raises(AgentHubError, match="permission"):
        await routes.execute_scoring_run(request, row.workspace_id, row.id, read, session)
    for _ in range(2):
        result = await routes.execute_scoring_run(
            request, row.workspace_id, row.id, manage, session
        )
        assert result["progress"] == "QUEUED"
    assert commits == [1]
    broker.send_task.assert_called_once_with(
        jobs.RESCORE_TASK,
        args=[str(row.workspace_id), str(row.id)],
        ignore_result=True,
        retry=False,
    )
    assert await routes.scoring_run_status(row.workspace_id, row.id, read, session) == result
    assert result["metrics_snapshot"] == {}
    session.scalar.return_value = None
    with pytest.raises(AgentHubError) as err:
        await routes.scoring_run_status(uuid4(), row.id, read, session)
    assert err.value.status_code == 404


@pytest.mark.asyncio
async def test_transport_failure_preserves_dispatch_and_reconciliation(caplog):
    row, session = fixture()
    broker = Mock()
    broker.send_task.side_effect = RuntimeError("private text")
    await jobs.dispatch(session, row.workspace_id, row.id, broker)
    assert jobs.progress(row) == "QUEUED" and "private text" not in caplog.text
    session.scalars.return_value = [row]
    broker.send_task.side_effect = None
    await jobs.reconcile(session, broker)
    assert broker.send_task.call_count == 2
    assert "SKIP LOCKED" in str(
        session.scalars.call_args.args[0].compile(dialect=postgresql.dialect())
    )


@pytest.mark.asyncio
async def test_worker_checks_real_evidence_hash_and_fails_closed():
    row, session = fixture()
    row.metrics_snapshot = {"dispatch_phase": "QUEUED"}
    source = NS(id=uuid4(), experiment_id=uuid4(), profile_version_id=None)
    session.scalar.side_effect = [row, row, row, source, None, row]
    session.scalars.return_value = [NS(id=uuid4(), kind="MODEL", payload_hash="changed")]
    await jobs.execute(session, row.workspace_id, row.id)
    assert row.state == "FAILED"
    assert row.metrics_snapshot == {"error_code": "EVALUATION_RESCORE_EVIDENCE_CHANGED"}
    await jobs.execute(session, row.workspace_id, row.id)
    session.scalars.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_unsolicited_execution_and_success_once(monkeypatch):
    row, session = fixture()

    async def finish(**kwargs):
        assert jobs.progress(row) == "RUNNING"
        row.state = "COMPLETED"
        row.metrics_snapshot = {"score": 1}

    mock = AsyncMock(side_effect=finish)
    monkeypatch.setattr(jobs.ScoringRunService, "execute_rescore", mock)
    await jobs.execute(session, row.workspace_id, row.id)
    mock.assert_not_awaited()
    row.metrics_snapshot = {"dispatch_phase": "QUEUED"}
    for _ in range(2):
        await jobs.execute(session, row.workspace_id, row.id)
    mock.assert_awaited_once()
    assert row.metrics_snapshot == {"score": 1}


def test_safety_quality_and_missing_signals():
    now = datetime.now(UTC)
    run = NS(status="SUCCEEDED", started_at=now, completed_at=now)
    data = terminal.observation(run, "Bearer abcdefgh1234")
    assert data["possible_secret"] and "abcdefgh" not in str(data)
    assert terminal.observation(run, "  ")["empty_output"]
    assert terminal.observation(run, "x" * 20000)["possible_secret"] is None
    assert terminal.scorer_ids({"ids": ["latency", "raw_text", {}]}) == ["latency"]
    for invalid in (-1, True, float("nan"), float("inf"), "12"):
        scores = score_online_observation(
            {"latency_ms": invalid, "safety_violation": "false"}, ["latency", "safety_violation"]
        )
        assert all(s["status"] == "NOT_AVAILABLE" for s in scores.values())


def test_thread_windows_minimum_cooldown_and_coverage():
    rows = [
        NS(
            thread_id=str(i),
            scores=score_online_observation(
                {"run_failure": i < 10, "latency_ms": None if i < 8 else 1},
                ["run_failure", "latency"],
            ),
        )
        for i in range(40)
    ]
    assert not terminal.drift_alerts(rows[0], rows[1:-1])
    assert not terminal.drift_alerts(rows[0], rows[1:5] * 20)
    codes = terminal.drift_alerts(rows[0], rows[1:])
    assert set(codes) == {"RUN_FAILURE_DRIFT", "LATENCY_COVERAGE_DROP"}
    rows[1].scores["_alerts"] = codes
    assert not terminal.drift_alerts(rows[0], rows[1:])


@pytest.mark.asyncio
async def test_terminal_worker_scores_once_and_redacts(caplog):
    row, session = fixture()
    now = datetime.now(UTC)
    run = NS(thread_id=uuid4(), status="SUCCEEDED", started_at=now, completed_at=now)
    session.execute.return_value = NS(one_or_none=lambda: run)
    policy = NS(id=uuid4(), sample_rate_bps=10000, salt="s", scorers={}, status="PUBLISHED")
    session.scalars.side_effect = [[policy], [], [policy]]
    sample = NS(
        id=uuid4(),
        thread_id=str(run.thread_id),
        policy_id=policy.id,
        state="SAMPLED",
        included=True,
    )
    session.scalar.side_effect = [
        policy,
        sample,
        "Bearer abcdefgh1234",
        sample,
        policy,
        policy,
        sample,
    ]
    session.flush = AsyncMock()
    for _ in range(2):
        await terminal.observe(session, row.workspace_id, row.id)
    session.flush.assert_awaited_once()
    assert sample.scores["_alerts"] == ["POSSIBLE_SECRET"]
    assert caplog.text.count("POSSIBLE_SECRET") == 1
    assert "abcdefgh" not in str(sample.scores) + caplog.text


def test_terminal_hook_defers_id_only_and_bad_task_ids(monkeypatch):
    pool = Mock()
    monkeypatch.setattr(terminal, "_pool", pool)
    broker = Mock()
    w, r = uuid4(), uuid4()
    assert terminal.enqueue_terminal(broker, w, r)
    broker.send_task.assert_not_called()
    pool.submit.call_args.args[0]()
    broker.send_task.assert_called_once_with(
        terminal.ONLINE_TASK, args=[str(w), str(r)], ignore_result=True, retry=False
    )
    runtime = Mock()
    monkeypatch.setattr(tasks, "run_in_worker_runtime", runtime)
    tasks.execute_scoring_run.run("bad", str(r))
    tasks.observe_terminal_run.run(str(w), "bad")
    runtime.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("execute", [False, True])
async def test_create_freezes_hash_and_only_dispatches_when_requested(monkeypatch, execute):
    from packages.core.canonical.json_hash import canonical_json_hash

    row, session = fixture()
    broker = Mock()
    request = NS(app=NS(state=NS(scoring_broker=broker)))
    evidence = NS(id=uuid4(), kind="MODEL", payload_hash="frozen")
    session.execute.return_value = [evidence]
    create = AsyncMock(return_value=row)
    monkeypatch.setattr(jobs.ScoringRunService, "create_rescore", create)
    result = await routes.create_and_optionally_execute_scoring_run(
        request,
        row.workspace_id,
        uuid4(),
        routes.ScoringRunCreateRequest(execute=execute),
        NS(user_id=uuid4(), permissions={"evaluation_manage"}),
        session,
    )
    assert create.call_args.kwargs["evidence_snapshot_hash"] == canonical_json_hash(
        [{"id": str(evidence.id), "kind": "MODEL", "payload_hash": "frozen"}]
    )
    assert broker.send_task.call_count == int(execute)
    assert result["progress"] == ("QUEUED" if execute else "PENDING")
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_policy_or_excluded_run_never_reads_output():
    row, session = fixture()
    session.execute.return_value = NS(one_or_none=lambda: None)
    await terminal.observe(session, row.workspace_id, row.id)
    session.scalars.assert_not_awaited()
    session.execute.return_value = NS(
        one_or_none=lambda: NS(
            thread_id=uuid4(), status="SUCCEEDED", started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
        )
    )
    session.scalars.side_effect = [[], [NS(scorers={}, salt="salt", sample_rate_bps=0)]]
    for _ in range(2):
        await terminal.observe(session, row.workspace_id, row.id)
    session.scalar.assert_not_awaited()
