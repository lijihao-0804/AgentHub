"""Real Redis/solo worker and FORCE RLS. Opt in with AGENTHUB_EVAL07_DOCKER=1."""

from datetime import timedelta
from uuid import uuid4

import pytest
from celery.beat import Scheduler
from sqlalchemy import func, select, text

from apps.worker.tasks.evaluation_online import PREFIX, TASK, WORKSPACES, celery_app
from packages.agent_runtime.models import AgentRun
from packages.evaluation.online import OnlineEvaluationService
from packages.evaluation.online.models import EvaluationOnlineSample as Sample
from packages.evaluation.online.sampling import is_included
from packages.threads.models import AgentThread
from tests.integration import test_eval07_runner as pg
from tests.integration import test_eval_celery_delivery as delivery
from tests.integration.test_m4c_agent_runtime import _seed

pytestmark = pg.pytestmark
isolated_pg = pg.isolated_pg
db = pg.db
cluster = delivery.cluster
rls_env = delivery.rls_env


@pytest.fixture(scope="module", autouse=True)
def private_network():
    docker = pg._docker
    network = docker("network", "create", f"online-{uuid4().hex}")

    def local(command, *args):
        if command == "run":
            return docker(command, "--network", network, *args)
        return docker(command, *args)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(pg, "_docker", local)
            patch.setattr(delivery, "_docker", local)
            yield
    finally:
        docker("network", "rm", network)


async def test_scheduled_recovery_with_forced_rls(db, cluster, rls_env):
    entry = celery_app.conf.beat_schedule["reconcile-online-samples"]
    assert entry["task"] == TASK and not entry.get("args") and not entry.get("kwargs")
    marker = "sk-syntheticSensitive12345"
    async with db() as session:
        # The maintenance login can discover policy owners only. All scoring
        # requires the scoped role and the correct transaction-local workspace.
        await session.execute(
            text("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM agenthub_worker")
        )
        await session.execute(
            text(
                "GRANT SELECT (workspace_id,status,sample_rate_bps) "
                "ON evaluation_online_policies TO agenthub_worker"
            )
        )
        assert await session.scalar(
            text(
                "SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class "
                "WHERE relname IN ("
                "'evaluation_online_samples','evaluation_online_policies','agent_runs')"
            )
        )
        bases = [await _seed(session, label=f"online-{uuid4().hex}") for _ in range(WORKSPACES + 1)]
        bases.sort(key=lambda b: b["workspace_id"])
        expected = {}
        for index, base in enumerate(bases):
            ws, user, version = base["workspace_id"], base["user"].id, base["version"]
            rate = 5000 if index == 0 else 10000
            policy = await OnlineEvaluationService(session).create_policy(
                workspace_id=ws,
                created_by=user,
                name="active",
                salt="test",
                sample_rate_bps=rate,
                status="PUBLISHED",
            )
            now = await session.scalar(select(func.clock_timestamp()))
            for included in [True, False] if index == 0 else [True]:
                thread = uuid4()
                while (
                    is_included(
                        salt="test", workspace_id=str(ws), thread_id=str(thread), rate_bps=rate
                    )
                    != included
                ):
                    thread = uuid4()
                session.add(
                    AgentThread(
                        id=thread,
                        workspace_id=ws,
                        agent_id=version.agent_id,
                        title="synthetic",
                        created_by=user,
                    )
                )
                await session.flush()
                for _ in range(1 if included else 100):
                    run_id = uuid4()
                    session.add(
                        AgentRun(
                            id=run_id,
                            workspace_id=ws,
                            agent_version_id=version.id,
                            resolved_spec_hash=version.resolved_spec_hash,
                            thread_id=thread,
                            input_text=marker,
                            final_output=marker,
                            created_by=user,
                            status="SUCCEEDED",
                            started_at=now - timedelta(seconds=10 if included else 2),
                            completed_at=now,
                        )
                    )
                    if included:
                        expected[ws] = (policy.id, run_id)
        await session.commit()

    client, broker, launch = cluster
    launch(**rls_env)
    assert client.blpop("ready", timeout=60)
    first, *_, last = expected

    def send(state="SUCCESS", **options):
        if options:
            job = broker.send_task(TASK, ignore_result=True, **options)
        else:
            scheduler = Scheduler(app=broker, lazy=True)
            scheduler.update_from_dict({"reconcile-online-samples": entry})
            job = scheduler.apply_async(scheduler.schedule["reconcile-online-samples"])
        assert client.blpop(TASK, timeout=30) == (TASK, f"{job.id}:{state}")

    async def check(owners):
        async with db() as session:
            rows = (await session.scalars(select(Sample))).all()
            assert len(rows) == len(owners)
            assert {r.workspace_id: (r.policy_id, r.source_run_id) for r in rows} == {
                ws: expected[ws] for ws in owners
            }
            assert all(r.state == "SCORED" and marker not in str(r.scores) for r in rows)

    send("FAILURE", kwargs={"workspace_id": str(last)})
    send("FAILURE", args=[str(first)])
    await check(set())
    with client.lock(f"{PREFIX}:lock", timeout=30):
        send()
        assert not client.exists(f"{PREFIX}:workspaces")
    await check(set())
    send(headers={"workspace_id": str(last)})
    await check(set(expected) - {first, last})
    cursor = client.get(f"{PREFIX}:{first}")
    assert cursor and cursor != "done" and marker not in cursor
    # A newer arrival must not displace the remaining older row. It belongs
    # to the next sweep, after cooldown.
    async with db() as session:
        old = await session.get(AgentRun, expected[first][1])
        newer = uuid4()
        session.add(
            AgentRun(
                id=newer,
                workspace_id=first,
                agent_version_id=old.agent_version_id,
                resolved_spec_hash=old.resolved_spec_hash,
                thread_id=old.thread_id,
                input_text=marker,
                final_output=marker,
                created_by=old.created_by,
                status="SUCCEEDED",
                completed_at=func.clock_timestamp(),
            )
        )
        await session.commit()
    send()
    await check(set(expected) - {first})
    send()
    await check(set(expected))
    assert client.get(f"{PREFIX}:{first}") == "done"
    send()
    await check(set(expected))
    send()
    await check(set(expected))
    assert 0 < client.ttl(f"{PREFIX}:{first}") <= 300
    client.delete(f"{PREFIX}:{first}")
    send()
    send()
    async with db() as session:
        rows = list(await session.scalars(select(Sample).where(Sample.workspace_id == first)))
        assert len(rows) == 2
        assert {row.source_run_id for row in rows} == {newer, expected[first][1]}
