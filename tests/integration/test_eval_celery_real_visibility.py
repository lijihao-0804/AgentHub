"""Slow opt-in. Two hard exits, the real Redis visibility interval and one idle worker."""

import json
import os
import time
from decimal import Decimal
from uuid import uuid4

import pytest

from tests.integration import test_eval_celery_delivery as delivery

pytestmark = delivery.pytestmark
isolated_pg = delivery.isolated_pg
db = delivery.db
rls_env = delivery.rls_env
cluster = delivery.cluster


async def test_dual_delivery_after_short_idle_timeout(db, cluster, rls_env):
    # The first two workers use the normal window to avoid racing the second crash.
    await _exercise_crashes(db, cluster, rls_env, seconds=2)


@pytest.mark.skipif(
    os.getenv("AGENTHUB_TEST_REAL_VISIBILITY") != "1",
    reason="requires over one hour with local Docker",
)
async def test_idle_worker_recovers_both_crashes_at_actual_default_expiry(db, cluster, rls_env):
    await _exercise_crashes(db, cluster, rls_env, seconds=3600)


async def _exercise_crashes(db, cluster, rls_env, *, seconds):
    client, broker, launch = cluster

    def start(window=3600):
        process = launch(**rls_env, EVAL_TEST_REDELIVERY="default" if window == 3600 else "short")
        assert client.blpop("ready", timeout=60) == ("ready", str(window))
        return process

    key = await delivery._plan(db)
    first = start()
    run_task_id = str(uuid4())
    client.set("die_before_ack", run_task_id)
    broker.send_task(
        delivery.EXPERIMENT_RUN_TASK_NAME, args=[str(key)], task_id=run_task_id, ignore_result=True
    )
    assert first.wait(timeout=60) == 74
    # The replacement must survive the replay of this very same task ID.
    assert client.getdel("die_before_ack") == run_task_id
    before, cases = await delivery._snapshot(db, key)
    assert before.status == delivery.RunStatus.SUCCEEDED
    async with db() as session:
        digest = await delivery._evidence_hash(session, before.workspace_id, key)
    score = await delivery._revision(db, before, digest)
    second = start()
    client.set("die_before_scoring", str(score.id))
    async with db() as session:
        await delivery.dispatch(session, before.workspace_id, score.id, broker)
    assert second.wait(timeout=60) == 75
    assert not client.exists("die_before_ack", "die_before_scoring")
    async with db() as session:
        interrupted = await session.get(delivery.Score, score.id)
        assert interrupted.metrics_snapshot["dispatch_phase"] == "RUNNING"
    assert client.llen("celery") == 0
    assert client.hlen("unacked") == client.zcard("unacked_index") == 2
    sent = {}
    for tag, raw in client.hgetall("unacked").items():
        headers = json.loads(raw)[0]["headers"]
        sent[headers["task"]] = (headers["id"], client.zscore("unacked_index", tag))
    assert sent[delivery.EXPERIMENT_RUN_TASK_NAME][0] == run_task_id
    score_task_id = sent[delivery.RESCORE_TASK][0]
    assert client.llen("calls") == 4

    idle = start(seconds)
    start_time = time.monotonic()
    print(f"Two unacknowledged deliveries. Waiting for the {seconds} second window.", flush=True)
    pending = set(sent)
    while pending:
        remaining = start_time + seconds + 300 - time.monotonic()
        assert remaining > 0
        message = client.blpop(sorted(pending), timeout=min(30, int(remaining) + 1))
        if message is None:
            assert idle.poll() is None, idle.returncode
            continue
        task, result = message
        task_id, timestamp = sent[task]
        age = time.time() - timestamp
        print(f"{task} elapsed {age:.3f}s", flush=True)
        assert seconds <= age < seconds + 400
        assert result == f"{task_id}:SUCCESS"
        pending.remove(task)
    # A barrier runs after both ACKs. Never enqueue work to wake the idle worker.
    barrier = "agenthub.reconcile_scoring_runs"
    job = broker.send_task(barrier, ignore_result=True)
    assert client.blpop(barrier, timeout=60) == (barrier, f"{job.id}:SUCCESS")
    assert sorted(client.lrange("deliveries", 0, -1)) == sorted(
        f"{job_id}:{flag}" for job_id in (run_task_id, score_task_id) for flag in (True, False)
    )
    # The barrier itself may still be awaiting its ACK when task_postrun fires.
    for raw in client.hvals("unacked"):
        assert json.loads(raw)[0]["headers"]["id"] == job.id
    assert client.hlen("unacked") <= 1 and client.zcard("unacked_index") <= 1
    after, replayed = await delivery._snapshot(db, key)
    assert after.status == delivery.RunStatus.SUCCEEDED
    assert before.lease_generation == after.lease_generation == 1
    assert {case.id for case in replayed} == {case.id for case in cases}
    assert sum(case.cost_amount for case in replayed) == Decimal("0.00008000")
    async with db() as session:
        completed = await session.get(delivery.Score, score.id)
        assert completed.state == "COMPLETED"
        assert completed.metrics_snapshot["evidence_snapshot_hash"] == digest
        assert completed.metrics_snapshot["case_count"] == 4
    assert client.llen("calls") == 4
