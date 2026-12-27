"""Opt in with AGENTHUB_EVAL07_DOCKER=1. Local, disposable PG and Redis only."""

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from uuid import uuid4

import pytest
from celery import Celery
from redis import Redis
from sqlalchemy import create_engine, func, select, text, update

from packages.agent_runtime.models import AgentRun
from packages.core.workspace_rls import set_enforcement
from packages.evaluation.history.models import EvaluationScoringRun as Score
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.online.models import EvaluationOnlineSample
from packages.evaluation.online.service import OnlineEvaluationService
from packages.evaluation.online.terminal import ONLINE_TASK
from packages.evaluation.queue import EXPERIMENT_RUN_TASK_NAME
from packages.evaluation.runner import ExperimentRunner
from packages.evaluation.scoring.dispatch import RESCORE_TASK, dispatch
from packages.threads.models import AgentThread
from scripts.bootstrap_checkpoint import bootstrap
from tests.integration.test_eval07_runner import (
    CaseStatus,
    Run,
    RunStatus,
    _docker,
    _plan,
    _seed,
    _snapshot,
    db,
    isolated_pg,
    pytestmark,
)
from tests.integration.test_eval_rescore_execution_p3 import _evidence_hash

__all__ = ["db", "isolated_pg", "pytestmark"]


async def _revision(db, run, digest):
    async with db() as session:
        row = await ScoringRunService(session).create_rescore(
            workspace_id=run.workspace_id,
            source_experiment_run_id=run.id,
            method_version="scoring-v1",
            created_by=run.created_by,
            evidence_snapshot_hash=digest,
        )
        await session.commit()
        return row


async def test_concurrent_revisions(db):
    key = await _plan(db)
    async with db() as session:
        assert await ExperimentRunner(db).cancel(session, run_id=key)
        run = await session.get(Run, key)
        digest = await _evidence_hash(session, run.workspace_id, key)
    results = await asyncio.gather(
        *(_revision(db, run, digest) for _ in range(12)), return_exceptions=True
    )
    assert [type(r).__name__ for r in results if isinstance(r, Exception)] == []
    rows = sorted(results, key=lambda r: r.revision)
    assert [r.revision for r in rows] == list(range(1, 13))
    assert [r.supersedes_scoring_run_id for r in rows] == [None, *(r.id for r in rows[:-1])]


def _worker():
    # Windows venv launchers can have a different PID from their interpreter.
    # The parent owns the pipe, so teardown also stops the actual interpreter.
    def stop_on_eof():
        sys.stdin.buffer.read()
        os._exit(0)

    Thread(target=stop_on_eof, daemon=True).start()
    from celery.signals import task_postrun, task_prerun, worker_ready

    from apps.worker.tasks import evaluation
    from tests.integration.test_m7c_experiment_runner import _CountingDriver

    client = Redis.from_url(os.environ["AGENTHUB_REDIS_URL"])
    if os.getenv("EVAL_TEST_REDELIVERY") == "short":
        evaluation.celery_app.conf.broker_transport_options.update(visibility_timeout=2)
    if os.getenv("EVAL_TEST_REDELIVERY"):
        original = ScoringRunService.execute_rescore

        async def interrupt_scoring(self, *, workspace_id, scoring_run_id):
            if client.getdel("die_before_scoring") == str(scoring_run_id).encode():
                os._exit(75)
            return await original(self, workspace_id=workspace_id, scoring_run_id=scoring_run_id)

        ScoringRunService.execute_rescore = interrupt_scoring

    class Driver(_CountingDriver):
        async def execute(self, session, *, run, variant, item):
            assert run.split == "DEV" and run.purpose == "DEVELOPMENT"
            if os.getenv("AGENTHUB_WORKSPACE_RLS_ENABLED"):
                from apps.worker.runtime import get_worker_runtime

                async with get_worker_runtime().session_factory() as scoped:
                    assert await scoped.scalar(text("SELECT current_user")) == "agenthub_workspace"
                    assert set(await scoped.scalars(select(Run.workspace_id))) == {run.workspace_id}
            client.rpush("calls", f"{run.id}:{variant.id}:{item.id}")
            if client.get("pause") == str(run.id).encode():
                client.rpush("entered", sys.argv[1])
                os._exit(73)
            return await super().execute(session, run=run, variant=variant, item=item)

    async def build(*args, **kwargs):
        return Driver()

    evaluation._build_driver = build

    @task_prerun.connect(weak=False)
    def started(task_id, task, **kwargs):
        if task.name in (EXPERIMENT_RUN_TASK_NAME, RESCORE_TASK):
            replay = bool(task.request.delivery_info.get("redelivered"))
            client.rpush("deliveries", f"{task_id}:{replay}")

    @worker_ready.connect(weak=False)
    def ready(sender, **kwargs):
        client.rpush("ready", sender.task_consumer.channel.visibility_timeout)

    @task_postrun.connect(weak=False)
    def done(task_id, state, task, **kwargs):
        if state == "SUCCESS" and client.get("die_before_ack") == task_id.encode():
            os._exit(74)
        client.rpush(task.name, f"{task_id}:{state}")

    evaluation.celery_app.worker_main(
        [
            "worker",
            "-P",
            "solo",
            "-c",
            "1",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "-n",
            f"eval-{uuid4().hex}@%h",
        ]
    )


@pytest.fixture
def cluster(isolated_pg, tmp_path):
    container = _docker(
        "run",
        "--pull=never",
        "--rm",
        "-d",
        "--name",
        f"eval-{uuid4().hex}",
        "-p",
        "127.0.0.1::6379",
        "redis:7-alpine",
        "redis-server",
        "--save",
        "",
    )
    processes = []
    try:
        host, port = _docker("port", container, "6379/tcp").split(":")
        assert host == "127.0.0.1" and int(port) != 6379
        url = f"redis://{host}:{port}/0"
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "PATH",
                "SYSTEMROOT",
                "TEMP",
                "TMP",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
            }
        }
        env.update(
            PYTHONPATH=str(Path.cwd()),
            AGENTHUB_DATABASE_URL=isolated_pg.database_url,
            AGENTHUB_BUILD_SHA="1" * 40,
            AGENTHUB_REDIS_URL=url,
            AGENTHUB_TESTING="false",
        )

        def launch(**overrides):
            processes.append(
                subprocess.Popen(
                    [sys.executable, "-m", __name__, str(len(processes))],
                    stdin=subprocess.PIPE,
                    cwd=tmp_path,
                    env={**env, **overrides},
                )
            )
            return processes[-1]

        with Redis.from_url(url, decode_responses=True) as client, Celery(broker=url) as broker:
            yield client, broker, launch
    finally:
        try:
            for process in processes:
                process.stdin.close()
            for process in processes:
                process.wait(timeout=15)
        finally:
            _docker("stop", "-t", "2", container)


async def test_duplicate_delivery(db, cluster):
    client, broker, launch = cluster
    processes = [launch(), launch()]
    for _ in processes:
        assert client.blpop("ready", timeout=60)

    def wait(name, count):
        ids = set()
        for _ in range(count):
            event = client.blpop(name, timeout=30)
            assert event and event[1].endswith(":SUCCESS"), event
            ids.add(event[1])
        assert len(ids) == count

    def deliver(name, args, count):
        for _ in range(count):
            broker.send_task(name, args=args, ignore_result=True, retry=False)
        wait(name, count)

    key = await _plan(db, max_concurrency=2)
    deliver("agenthub.execute_experiment_run", [str(key)], 16)
    run, _ = await _snapshot(db, key)
    assert run.status == RunStatus.SUCCEEDED and run.lease_generation == 1
    async with db() as session:
        digest = await _evidence_hash(session, run.workspace_id, key)
    rows = [await _revision(db, run, digest) for _ in range(4)]
    bad = await _revision(db, run, "f" * 64)

    async def enqueue(row):
        async with db() as session:
            await dispatch(session, run.workspace_id, row.id, broker)

    with patch.object(broker, "send_task", wraps=broker.send_task) as send:
        await asyncio.gather(*(enqueue(r) for r in [*rows, bad] * 4))
        assert send.call_count == 5
        assert {call.kwargs["args"][1] for call in send.call_args_list} == {
            str(row.id) for row in [*rows, bad]
        }
    wait(RESCORE_TASK, 5)
    deliver(RESCORE_TASK, [str(run.workspace_id), str(rows[0].id)], 16)
    async with db() as session:
        scores = list(
            await session.scalars(
                select(Score).where(Score.source_experiment_run_id == key).order_by(Score.revision)
            )
        )
        assert [s.state for s in scores] == ["COMPLETED"] * 4 + ["FAILED"]
        assert scores[-1].metrics_snapshot == {"error_code": "EVALUATION_RESCORE_EVIDENCE_CHANGED"}
        assert all(s.metrics_snapshot["case_count"] == 4 for s in scores[:-1])

    # Lost publication and death after persisting RUNNING are both recoverable.
    stale = [await _revision(db, run, digest) for _ in range(2)]
    async with db() as session:
        for row, phase in zip(stale, ("QUEUED", "RUNNING"), strict=True):
            await session.execute(
                update(Score)
                .where(Score.id == row.id)
                .values(metrics_snapshot={"dispatch_phase": phase, "dispatch_at": 1})
            )
        await session.commit()
    deliver("agenthub.reconcile_scoring_runs", [], 4)
    wait(RESCORE_TASK, 2)
    async with db() as session:
        for row in stale:
            recovered = await session.get(Score, row.id)
            assert recovered.state == "COMPLETED"
            assert recovered.metrics_snapshot["evidence_snapshot_hash"] == digest
    _, cases = await _snapshot(db, key)
    assert sum(c.cost_amount for c in cases) == Decimal("0.00008000")
    assert sum(c.total_tokens for c in cases) == 600
    calls = client.lrange("calls", 0, -1)
    assert len(calls) == len(set(calls)) == 4
    assert client.llen(RESCORE_TASK) == 0

    async with db() as session:
        base = await _seed(session, label=f"online-{uuid4().hex}")
        version = base["version"]
        ws, user = base["workspace_id"], base["user"].id
        thread = AgentThread(
            workspace_id=ws, agent_id=version.agent_id, title="synthetic", created_by=user
        )
        session.add(thread)
        await session.flush()
        service = OnlineEvaluationService(session)
        params = dict(workspace_id=ws, created_by=user, sample_rate_bps=10000, salt="synthetic")
        active = await service.create_policy(**params, name="active", status="PUBLISHED")
        terminal = AgentRun(
            workspace_id=ws,
            agent_version_id=version.id,
            thread_id=thread.id,
            input_text="synthetic",
            final_output="synthetic output",
            created_by=user,
            status="SUCCEEDED",
            completed_at=func.clock_timestamp(),
            resolved_spec_hash=version.resolved_spec_hash,
        )
        session.add(terminal)
        await session.flush()
        await service.create_policy(**params, name="late", status="PUBLISHED")
        await session.commit()
    deliver(ONLINE_TASK, [str(ws), str(terminal.id)], 16)
    async with db() as session:
        sample = (
            await session.scalars(
                select(EvaluationOnlineSample).where(EvaluationOnlineSample.workspace_id == ws)
            )
        ).one()
        assert sample.policy_id == active.id and sample.state == "SCORED"
        assert "synthetic output" not in str(sample.scores)

    # Stop a worker in the driver after the claim commits. Advance the lease
    # explicitly instead of sleeping through the production timeout.
    lost = await _plan(db)
    client.set("pause", str(lost))
    broker.send_task("agenthub.execute_experiment_run", args=[str(lost)], ignore_result=True)
    entered = client.blpop("entered", timeout=30)
    assert entered
    assert processes[int(entered[1])].wait(timeout=15) == 73
    async with db() as session:
        assert await ExperimentRunner(db).cancel(session, run_id=lost)
        await session.execute(
            update(Run)
            .where(Run.id == lost)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()
    deliver("agenthub.reconcile_evaluation_runs", [], 2)
    client.delete("pause")
    deliver("agenthub.execute_experiment_run", [str(lost)], 4)
    cancelled, cases = await _snapshot(db, lost)
    assert cancelled.status == RunStatus.CANCELLED and cancelled.lease_owner is None
    assert all(c.status == CaseStatus.CANCELLED and not c.cost_amount for c in cases)
    assert client.llen("calls") == 5


@pytest.fixture(scope="module")
def rls_env(isolated_pg):
    engine = create_engine(isolated_pg.database_sync_url)
    urls = {}
    try:
        with engine.begin() as conn:
            for role in ("agenthub_workspace", "agenthub_control", "agenthub_worker"):
                password = uuid4().hex
                conn.exec_driver_sql(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
                urls[role] = engine.url.set(
                    drivername="postgresql+asyncpg", username=role, password=password
                ).render_as_string(hide_password=False)
            conn.exec_driver_sql(
                "GRANT SELECT ON evaluation_experiment_runs, evaluation_scoring_runs "
                "TO agenthub_control"
            )
            conn.exec_driver_sql(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
                "TO agenthub_workspace, agenthub_worker"
            )
            set_enforcement(conn, enabled=True)
        # Worker role checks also require the three framework checkpoint guards.
        # Bootstrap uses its own connection after the public DDL has committed.
        bootstrap(isolated_pg.database_url)
    finally:
        engine.dispose()
    return dict(
        AGENTHUB_WORKSPACE_RLS_ENABLED="true",
        AGENTHUB_PROCESS_ROLE="worker",
        AGENTHUB_DATABASE_URL=urls["agenthub_workspace"],
        AGENTHUB_RLS_CONTROL_DATABASE_URL=urls["agenthub_control"],
        AGENTHUB_RLS_WORKER_DATABASE_URL=urls["agenthub_worker"],
        AGENTHUB_EVALUATION_ENQUEUE_GRACE_SECONDS="0",
        AGENTHUB_EVALUATION_RECONCILIATION_BATCH_SIZE="1",
    )


async def test_rls_lost_message_behind_live_cancellation(db, cluster, rls_env):
    client, broker, launch = cluster
    # A live worker still owns this cancellation. It cannot be settled yet.
    busy = await _plan(db)
    runner = ExperimentRunner(db)
    async with db() as session:
        await runner.prepare_run(session, run_id=busy)
        assert await runner.claim_run(session, run_id=busy, owner="active", lease_seconds=300)
        assert await runner.claim_case(session, run_id=busy, owner="active")
        assert await runner.cancel(session, run_id=busy)

    key = await _plan(db)
    lost = broker.send_task(EXPERIMENT_RUN_TASK_NAME, args=[str(key)], ignore_result=True)
    # No consumer yet. Drop only this confirmed message in our disposable broker.
    assert json.loads(client.rpop("celery"))["headers"]["id"] == lost.id
    assert client.llen("celery") == client.hlen("unacked") == 0
    launch(**rls_env)
    assert client.blpop("ready", timeout=60)
    reconcile = "agenthub.reconcile_evaluation_runs"
    job = broker.send_task(reconcile, ignore_result=True)
    assert client.blpop(reconcile, timeout=30) == (reconcile, f"{job.id}:SUCCESS")
    restored = client.blpop(EXPERIMENT_RUN_TASK_NAME, timeout=10)
    assert restored and restored[1].endswith(":SUCCESS")
    assert restored[1] != f"{lost.id}:SUCCESS"
    run, cases = await _snapshot(db, key)
    assert run.status == RunStatus.SUCCEEDED
    assert sum(c.total_tokens for c in cases) == 600
    assert client.llen("calls") == 4
    active, _ = await _snapshot(db, busy)
    assert active.status == RunStatus.CANCEL_REQUESTED and active.lease_owner == "active"


@pytest.mark.parametrize("mode", ["default", "short"])
async def test_rls_visibility_timeout_after_commit(db, cluster, rls_env, mode):
    client, broker, launch = cluster
    env = dict(rls_env, EVAL_TEST_REDELIVERY=mode)
    visibility = 3600 if mode == "default" else 2

    def restart():
        worker = launch(**env)
        assert client.blpop("ready", timeout=60) == ("ready", str(visibility))
        return worker

    async def expire(tag):
        stamp = client.zscore("unacked_index", tag)
        if mode == "default":
            assert time.time() - stamp < visibility
            assert client.zadd("unacked_index", {tag: stamp - visibility}, xx=True, ch=True) == 1
        else:
            await asyncio.sleep(max(0, stamp + visibility + 0.1 - time.time()))

    key = await _plan(db)
    worker = restart()
    task_id = str(uuid4())
    client.set("die_before_ack", task_id)
    broker.send_task(EXPERIMENT_RUN_TASK_NAME, args=[str(key)], task_id=task_id, ignore_result=True)
    assert worker.wait(timeout=45) == 74
    assert client.lrange("deliveries", 0, -1) == [f"{task_id}:False"]
    assert client.llen("celery") == 0
    assert client.hlen("unacked") == client.zcard("unacked_index") == 1
    tag, raw = next(iter(client.hgetall("unacked").items()))
    assert json.loads(raw)[0]["headers"]["id"] == task_id
    before, cases = await _snapshot(db, key)
    assert before.status == RunStatus.SUCCEEDED
    client.delete("die_before_ack")
    # No republish, beat or manual restore. Only the hour-long case is aged.
    await expire(tag)
    replacement = restart()
    started = time.monotonic()
    assert client.blpop(EXPERIMENT_RUN_TASK_NAME, timeout=30) == (
        EXPERIMENT_RUN_TASK_NAME,
        f"{task_id}:SUCCESS",
    )
    print(f"{mode} run ready-to-result {time.monotonic() - started:.3f}s")
    assert client.lrange("deliveries", 0, -1) == [f"{task_id}:False", f"{task_id}:True"]
    # A subsequent task can only start once the solo worker has acknowledged.
    barrier = "agenthub.reconcile_scoring_runs"
    job = broker.send_task(barrier, ignore_result=True)
    assert client.blpop(barrier, timeout=30) == (barrier, f"{job.id}:SUCCESS")
    assert not client.hexists("unacked", tag) and client.zscore("unacked_index", tag) is None
    after, replayed = await _snapshot(db, key)
    assert after.status == RunStatus.SUCCEEDED
    assert before.lease_generation == after.lease_generation == 1
    assert {c.id for c in cases} == {c.id for c in replayed}
    assert sum(c.cost_amount for c in replayed) == Decimal("0.00008000")
    assert client.llen("calls") == 4

    # A second crash interrupts real scoring between the durable RUNNING
    # transition and the calculation. Do not run reconciliation to recover it.
    async with db() as session:
        digest = await _evidence_hash(session, after.workspace_id, key)
    score = await _revision(db, after, digest)
    client.set("die_before_scoring", str(score.id))
    async with db() as session:
        await dispatch(session, after.workspace_id, score.id, broker)
    assert replacement.wait(timeout=45) == 75
    async with db() as session:
        interrupted = await session.get(Score, score.id)
        assert interrupted.metrics_snapshot["dispatch_phase"] == "RUNNING"
    assert client.hlen("unacked") == client.zcard("unacked_index") == 1
    score_tag, raw = next(iter(client.hgetall("unacked").items()))
    headers = json.loads(raw)[0]["headers"]
    assert headers["task"] == RESCORE_TASK
    score_task = headers["id"]
    await expire(score_tag)
    restart()
    started = time.monotonic()
    assert client.blpop(RESCORE_TASK, timeout=30) == (RESCORE_TASK, f"{score_task}:SUCCESS")
    print(f"{mode} score ready-to-result {time.monotonic() - started:.3f}s")
    assert client.lrange("deliveries", 2, -1) == [f"{score_task}:False", f"{score_task}:True"]
    async with db() as session:
        completed = await session.get(Score, score.id)
        assert completed.state == "COMPLETED"
        assert completed.metrics_snapshot["evidence_snapshot_hash"] == digest
        assert completed.metrics_snapshot["case_count"] == 4
    assert client.llen("calls") == 4


async def test_rls_idle_redelivery_during_live_cancellation(db, cluster, rls_env):
    client, broker, launch = cluster
    key = await _plan(db)
    client.set("pause", str(key))
    worker = launch(**rls_env)
    assert client.blpop("ready", timeout=60) == ("ready", "3600")
    job = broker.send_task(EXPERIMENT_RUN_TASK_NAME, args=[str(key)], ignore_result=True)
    assert worker.wait(timeout=45) == 73
    client.delete("pause")
    async with db() as session:
        await session.execute(
            update(Run)
            .where(Run.id == key)
            .values(lease_expires_at=datetime.now(UTC) + timedelta(seconds=300))
        )
        assert await ExperimentRunner(db).cancel(session, run_id=key)
        await session.commit()
    before, _ = await _snapshot(db, key)
    launch(**rls_env)
    assert client.blpop("ready", timeout=60) == ("ready", "3600")
    # Miss startup restoration deliberately. No new tasks until idle replay.
    await asyncio.sleep(3)
    assert client.lrange("deliveries", 0, -1) == [f"{job.id}:False"]
    (tag,) = client.hkeys("unacked")
    assert client.zadd("unacked_index", {tag: time.time() - 3601}, xx=True, ch=True) == 1
    started = time.monotonic()
    assert client.blpop(EXPERIMENT_RUN_TASK_NAME, timeout=130) == (
        EXPERIMENT_RUN_TASK_NAME,
        f"{job.id}:SUCCESS",
    )
    print(f"idle age-to-result {time.monotonic() - started:.3f}s")
    assert client.lrange("deliveries", 0, -1) == [f"{job.id}:False", f"{job.id}:True"]
    after, _ = await _snapshot(db, key)
    assert after.status == RunStatus.CANCEL_REQUESTED
    assert before.lease_owner == after.lease_owner and after.lease_owner
    assert before.lease_generation == after.lease_generation == 1
    assert client.llen("calls") == 1


if __name__ == "__main__":
    _worker()
