"""Synthetic calibration and real Beat publication, Redis, solo worker, FORCE RLS."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from celery.beat import Scheduler
from redis import Redis
from sqlalchemy import select, text

from apps.worker.tasks import judge_calibration as drift
from packages.evaluation.calibration.models import JudgeCalibrationRun as Run
from packages.evaluation.calibration.models import RubricVersion
from packages.evaluation.calibration.prediction import PROMPT_VERSION
from packages.evaluation.calibration.reviews import (
    CalibrationSet,
    Labels,
    ReviewService,
    report_hash,
)
from packages.evaluation.scoring.models import EvaluationProfile
from packages.model_gateway.contracts import ModelResponse
from tests.integration import test_eval_celery_delivery as delivery
from tests.integration import test_eval_online_worker_rls as isolated
from tests.integration.test_m4c_agent_runtime import _seed

pytestmark = isolated.pytestmark
private_network = isolated.private_network
isolated_pg = isolated.isolated_pg
db = isolated.db
cluster = isolated.cluster
rls_env = isolated.rls_env
TASK = "agenthub.monitor_judge_drift"
MARKER = "synthetic-drift-private"


def _worker():
    client = Redis.from_url(os.environ["AGENTHUB_REDIS_URL"], decode_responses=True)

    async def synthetic(self, context, plan, request):
        async with self.session_factory() as session:
            assert await session.scalar(text("SELECT current_user")) == "agenthub_workspace"
            assert {str(ws) for ws in await session.scalars(select(Run.workspace_id))} == {
                context.workspace_id
            }
        payload = json.loads(request.messages[1].content)
        assert set(payload) == {"language", "domain", "rubric", "prompt", "answer", "reference"}
        assert payload["prompt"] in ("synthetic-a", "synthetic-b")
        assert payload["answer"] == MARKER
        assert plan.primary.provider == "fake" and not plan.fallbacks and not request.tools
        client.incr(f"calls:{context.workspace_id}")
        mode = client.get(f"mode:{context.workspace_id}")
        if mode == "crash":
            os._exit(76)
        if mode == "ambiguous":
            raise TimeoutError(MARKER)
        label = "PASS" if mode == "reject" or payload["prompt"] == "synthetic-a" else "REJECT"
        return ModelResponse(
            provider="fake", model=plan.primary.model, content=label, finish_reason="stop"
        )

    drift.SessionScopedModelGenerator.generate_resolved = synthetic
    delivery._worker()


@pytest.fixture
def launch_worker(cluster, rls_env, tmp_path):
    client, broker, _ = cluster
    processes = []

    def launch(bindings):
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA"}
        }
        env.update(
            rls_env,
            PYTHONPATH=str(Path.cwd()),
            AGENTHUB_TESTING="false",
            AGENTHUB_REDIS_URL=broker.conf.broker_url,
            PYTHONDONTWRITEBYTECODE="1",
        )
        env[drift.ENV] = json.dumps([b.model_dump(mode="json") for b in bindings])
        process = subprocess.Popen(
            [sys.executable, "-m", __name__], cwd=tmp_path, env=env, stdin=subprocess.PIPE
        )
        processes.append(process)
        assert client.blpop("ready", timeout=60)
        return process

    try:
        yield launch
    finally:
        for process in processes:
            process.stdin.close()
            process.wait(timeout=15)


async def _calibrate(db):
    async with db() as session:
        base = await _seed(session, label=f"drift-{uuid4().hex}")
        ws, user, model = base["workspace_id"], base["user"].id, base["profile"]
        model.capabilities = {"max_context_tokens": 8192}
        rubric = RubricVersion(
            workspace_id=ws,
            created_by=user,
            name="binary",
            version="1",
            dimensions={"correct": "synthetic"},
        )
        target = EvaluationProfile(workspace_id=ws, created_by=user, name="synthetic")
        session.add_all([rubric, target])
        await session.commit()
        await session.refresh(model)
        gold = {"a": "PASS", "b": "REJECT", "dev": "PASS"}
        service = ReviewService(session, ws)
        run = await service.create(
            user,
            CalibrationSet(
                profile_id=target.id,
                scorer_id="judge",
                model_profile_id=model.id,
                model=model.model,
                prompt_version=PROMPT_VERSION,
                rubric_version_id=rubric.id,
                language="en",
                samples=[
                    dict(
                        key=k,
                        split="DEV" if k == "dev" else "HOLDOUT",
                        prompt=f"synthetic-{k}",
                        answer=MARKER,
                        prediction=v,
                    )
                    for k, v in gold.items()
                ],
            ),
        )
        for _ in range(2):
            await service.review(run.id, uuid4(), Labels(labels=gold))
        await service.adjudicate(run.id, user, Labels(labels={}))
        assert run.status == "CALIBRATED" and run.metrics["accuracy"] == 1
        run.next_check_at = datetime.now(UTC) - timedelta(hours=2)
        await session.commit()
        return drift.DriftBinding(
            workspace_id=ws,
            run_id=run.id,
            actor_id=user,
            report_hash=run.report_hash,
            max_samples=2,
        )


async def _read(db, binding):
    async with db() as session:
        row = await session.get(Run, binding.run_id)
        assert row.report_hash == report_hash(row) == binding.report_hash
        assert MARKER not in str(row.drift_checks)
        return row


async def test_lost_delivery_recovery_and_fenced_replay(db, cluster, launch_worker, capfd):
    client, broker, _ = cluster
    async with db() as session:
        await session.execute(
            text("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM agenthub_worker, agenthub_control")
        )
        assert await session.scalar(
            text(
                "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class "
                "WHERE relname='evaluation_judge_calibration_runs'"
            )
        )
        await session.commit()
    good, bad, unknown, crash = [await _calibrate(db) for _ in range(4)]
    bindings = [good, bad, unknown, crash]

    async def set_fault_deadlines(offset):
        async with db() as session:
            for binding in (unknown, crash):
                row = await session.get(Run, binding.run_id)
                row.next_check_at = datetime.now(UTC) + offset
            await session.commit()

    await set_fault_deadlines(timedelta(days=1))
    key = "monitor-judge-drift"
    entry = drift.celery_app.conf.beat_schedule[key]
    assert entry["task"] == TASK and not entry.get("args") and not entry.get("kwargs")
    scheduler = Scheduler(app=broker, lazy=True)
    scheduler.update_from_dict({key: entry})

    def tick():
        return scheduler.apply_async(scheduler.schedule[key])

    def wait(job, state):
        assert client.blpop(TASK, timeout=30) == (TASK, f"{job.id}:{state}")

    def calls():
        return [int(client.get(f"calls:{b.workspace_id}") or 0) for b in bindings]

    # Consume and ACK the scheduled message before any worker can execute it.
    with broker.connection_for_read() as conn, conn.SimpleQueue("celery") as inbox:
        lost = tick()
        msg = inbox.get(timeout=5)
        assert msg.headers["id"] == lost.id and msg.payload[:2] == [[], {}]
        assert MARKER not in str(msg.payload)
        msg.ack()
    for b in bindings:
        assert not (await _read(db, b)).drift_checks
    worker = launch_worker(bindings)
    wait(broker.send_task(TASK, args=[str(good.workspace_id)], ignore_result=True), "FAILURE")
    wait(tick(), "FAILURE")  # control role has no SELECT grant
    assert calls() == [0, 0, 0, 0]
    async with db() as session:
        await session.execute(text("GRANT SELECT (id) ON workspaces TO agenthub_control"))
        await session.commit()
    client.set(f"mode:{bad.workspace_id}", "reject")
    wait(tick(), "SUCCESS")
    assert calls() == [2, 2, 0, 0]
    recovered = [await _read(db, binding) for binding in (good, bad)]
    assert [row.status for row in recovered] == ["CALIBRATED", "REJECTED"]
    assert [row.drift_checks[0]["metrics"]["accuracy"] for row in recovered] == [1.0, 0.5]
    wait(tick(), "SUCCESS")
    assert calls() == [2, 2, 0, 0]
    for before, binding in zip(recovered, (good, bad), strict=True):
        after = await _read(db, binding)
        assert after.drift_checks == before.drift_checks
        assert after.next_check_at == before.next_check_at

    # Move just the two remaining fixtures past their deadlines. Losing the
    # worker after reservation must never automatically repeat a generation.
    await set_fault_deadlines(-timedelta(hours=1))
    client.set(f"mode:{unknown.workspace_id}", "ambiguous")
    client.set(f"mode:{crash.workspace_id}", "crash")
    tick()
    assert worker.wait(timeout=45) == 76
    assert calls() == [2, 2, 1, 1]
    rows = [await _read(db, b) for b in bindings]
    assert [r.drift_checks[0]["status"] for r in rows] == [
        "CALIBRATED",
        "REJECTED",
        "UNKNOWN_OUTCOME",
        "DISPATCH_RESERVED",
    ]
    assert rows[0].next_check_at > datetime.now(UTC)
    assert rows[1].next_check_at is None
    assert rows[1].status == "REJECTED"
    assert rows[2].next_check_at < datetime.now(UTC) and rows[3].next_check_at < datetime.now(UTC)
    for binding in bindings:
        client.delete(f"mode:{binding.workspace_id}")
    launch_worker(bindings)
    for _ in range(2):
        wait(tick(), "FAILURE")
    assert calls() == [2, 2, 1, 1]
    for b, before in zip(bindings, rows, strict=True):
        after = await _read(db, b)
        assert len(after.drift_checks) == 1 and after.drift_checks == before.drift_checks
        assert after.next_check_at == before.next_check_at
    output = capfd.readouterr()
    assert MARKER not in output.out + output.err


if __name__ == "__main__":
    _worker()
