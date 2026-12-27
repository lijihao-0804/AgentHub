"""Opt in with AGENTHUB_RT07_DOCKER=1. Real Beat ticks and execution lease (~4 min)."""

import asyncio
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread
from uuid import UUID, uuid4

import pytest
from redis import Redis
from sqlalchemy import func, select

from packages.agent_runtime.graph.execution_lease import LEASE_SECONDS, run_execution_lease
from packages.agent_runtime.models import AgentRun, AgentRunEvent
from packages.core.database import create_database
from tests.integration.test_eval07_runner import _docker
from tests.integration.test_eval07_runner import db as db
from tests.integration.test_eval07_runner import isolated_pg as isolated_pg
from tests.integration.test_eval_celery_delivery import rls_env as rls_env
from tests.integration.test_hidden_runtime_recovery import seed_run
from tests.integration.test_m4c_agent_runtime import _seed

TASK = "agenthub.reconcile_approval_runs"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("AGENTHUB_RT07_DOCKER") != "1", reason="local Docker opt-in"),
]


async def _claim():
    _, factory = create_database(os.environ["AGENTHUB_DATABASE_URL"])
    async with run_execution_lease(
        factory, UUID(sys.argv[2]), UUID(sys.argv[3]), allowed_statuses={"RUNNING"}
    ) as token:
        assert token
        os._exit(73)


def _child():
    def stop():
        sys.stdin.buffer.read()
        os._exit(0)

    Thread(target=stop, daemon=True).start()
    if sys.argv[1] == "claim":
        asyncio.run(_claim())
        return

    from celery.signals import after_task_publish, task_postrun, worker_ready

    from apps.worker.celery_app import celery_app

    client = Redis.from_url(os.environ["AGENTHUB_REDIS_URL"])
    assert celery_app.conf.beat_schedule["reconcile-approval-runs"] == {
        "task": TASK,
        "schedule": 30.0,
        "options": {"expires": 30},
    }
    # Leave production cadence intact. No consumers for unrelated periodic jobs.
    celery_app.conf.task_routes = {TASK: {"queue": "rt07"}}

    @after_task_publish.connect(weak=False)
    def published(sender, headers, **kwargs):
        if sender == TASK:
            client.rpush("published", f"{headers['id']} {time.time()}")

    @worker_ready.connect(weak=False)
    def ready(**kwargs):
        client.rpush("ready", "yes")

    @task_postrun.connect(weak=False)
    def finished(task_id, task, state, **kwargs):
        if task.name == TASK:
            client.rpush("done", f"{task_id} {state} {time.time()}")

    if sys.argv[1] == "beat":
        celery_app.start(["beat", "--schedule", "rt07-schedule", "--pidfile="])
    else:
        celery_app.worker_main(
            [
                "worker",
                "-P",
                "solo",
                "-c",
                "1",
                "-Q",
                "rt07",
                "--without-gossip",
                "--without-mingle",
                "--without-heartbeat",
            ]
        )


@pytest.fixture
def live(tmp_path, isolated_pg, rls_env):
    container = _docker(
        "run",
        "--pull=never",
        "--rm",
        "-d",
        "--name",
        f"rt07-{uuid4().hex}",
        "-p",
        "127.0.0.1::6379",
        "redis:7-alpine",
        "redis-server",
        "--save",
        "",
    )
    children = []
    try:
        host, port = _docker("port", container, "6379/tcp").split(":")
        assert host == "127.0.0.1" and int(port) != 6379
        url = f"redis://{host}:{port}/0"
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA"}
        }
        env.update(
            PYTHONPATH=str(Path.cwd()),
            AGENTHUB_REDIS_URL=url,
            AGENTHUB_TESTING="false",
            AGENTHUB_APPROVAL_RECONCILIATION_BATCH_SIZE="4",
        )

        def launch(role, *args):
            settings = (
                dict(AGENTHUB_DATABASE_URL=isolated_pg.database_url) if role == "claim" else rls_env
            )
            proc = subprocess.Popen(
                [sys.executable, "-m", __name__, role, *args],
                env={**env, **settings},
                cwd=tmp_path,
                stdin=subprocess.PIPE,
            )
            children.append(proc)
            return proc

        with Redis.from_url(url, decode_responses=True) as client:
            launch("worker")
            assert client.blpop("ready", timeout=60)
            yield client, launch
    finally:
        try:
            for proc in children:
                proc.stdin.close()
            for proc in children:
                proc.wait(timeout=15)
        finally:
            print("removed Redis", _docker("stop", "-t", "2", container))


async def test_live_beat_skips_locked_heads_then_recovers_real_lease(db, live):
    client, launch = live
    _, natural = await seed_run(db)
    lost = [(await seed_run(db))[1].id for _ in range(7)]
    waits = []
    async with db() as session:
        base = await _seed(session, label=uuid4().hex, runtime={"max_wall_seconds": 60})
        now = datetime.now(UTC)
        for i, key in enumerate(lost):
            run = await session.get(AgentRun, key)
            run.execution_owner = uuid4().hex
            run.execution_lease_expires_at = now - timedelta(seconds=10 - i)
        for seconds in (90, 89, 88):
            wait = AgentRun(
                workspace_id=base["workspace_id"],
                agent_version_id=base["version"].id,
                input_text="synthetic",
                created_by=base["user"].id,
                status="WAITING_APPROVAL",
                started_at=now - timedelta(seconds=seconds),
            )
            session.add(wait)
            waits.append(wait)
        await session.commit()
    waits = [run.id for run in waits]
    start = time.time()
    assert launch("claim", str(natural.workspace_id), str(natural.id)).wait(timeout=45) == 73
    async with db() as session:
        current = await session.get(AgentRun, natural.id)
        expiry = current.execution_lease_expires_at.timestamp()
        assert (
            current.execution_owner
            and start + LEASE_SECONDS - 1 <= expiry <= time.time() + LEASE_SECONDS + 1
        )
    ids = [*lost, *waits, natural.id]
    last = None
    async with db() as lock:
        await lock.execute(
            select(AgentRun).where(AgentRun.id.in_([lost[0], waits[0]])).with_for_update()
        )
        launch("beat")
        for tick in range(1, 10):
            published = await asyncio.to_thread(client.blpop, "published", timeout=60)
            assert published
            task_id, sent = published[1].split()
            sent = float(sent)
            finished = await asyncio.to_thread(client.blpop, "done", timeout=20)
            assert finished
            received, state, end = finished[1].split()
            assert received == task_id and state == "SUCCESS"
            if last is not None:
                assert 25 < sent - last < 40
            last = sent
            async with db() as session:
                rows = {
                    r.id: r
                    for r in await session.scalars(select(AgentRun).where(AgentRun.id.in_(ids)))
                }
                events = dict(
                    (
                        await session.execute(
                            select(AgentRunEvent.agent_run_id, func.count())
                            .where(
                                AgentRunEvent.agent_run_id.in_(ids),
                                AgentRunEvent.event_type == "run.failed",
                            )
                            .group_by(AgentRunEvent.agent_run_id)
                        )
                    ).all()
                )
            fenced = {key for key in lost if rows[key].status == "NEEDS_ATTENTION"}
            closed = {key for key in waits if rows[key].failure_code == "AGENT_WALL_TIMEOUT"}
            print(
                "tick",
                tick,
                "sent",
                sent,
                "elapsed",
                round(float(end) - sent, 3),
                "fenced",
                len(fenced),
                "timeouts",
                len(closed),
                "expiry delta",
                round(float(end) - expiry, 3),
                flush=True,
            )
            if tick <= 2:
                assert lost[0] not in fenced and waits[0] not in closed
                assert (len(fenced), len(closed)) == (3 * tick, tick)
                if tick == 2:
                    await lock.rollback()
            else:
                assert (len(fenced), len(closed)) == (7, 3)
            real = rows[natural.id]
            if real.status == "NEEDS_ATTENTION":
                assert tick >= 3 and real.failure_code == "RUN_EXECUTION_LEASE_EXPIRED"
                assert real.execution_owner is None and real.execution_lease_expires_at is None
                assert 0 <= real.completed_at.timestamp() - expiry < 40
                assert events == dict.fromkeys(ids, 1)
                break
            assert real.status == "RUNNING" and real.execution_owner == current.execution_owner
            assert natural.id not in events and sent < expiry + 1
        else:
            pytest.fail("Lease not fenced by Beat")


if __name__ == "__main__":
    _child()
