"""Short E52 mechanism checks. Only disposable, loopback Docker services."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import secrets
import subprocess
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import psycopg
import redis.asyncio as redis
from sqlalchemy import event, text, update

import packages.evaluation.models  # noqa: F401 -- register release policy FK
import packages.threads.models  # noqa: F401 -- register Run FKs
from apps.worker.runtime import WorkerRuntime
from packages.agent_runtime.event_store import RunEventRecorder
from packages.agent_runtime.event_wakeup import RedisRunEventWakeup, run_events_channel
from packages.agent_runtime.events import AgentEvent, AgentEventType
from packages.agent_runtime.models import Agent, AgentRun, AgentRunEvent, AgentVersion, RunStep
from packages.agent_runtime.runtime_service import AgentRunService
from packages.control_plane.models import Organization, User, Workspace
from packages.core.config.settings import Settings
from packages.core.database import Base, create_database
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.threads.coach_models import CoachBinding
from packages.threads.coach_requests import CoachRequest


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, timeout=15).strip()


@contextmanager
def isolated():
    if os.getenv("DOCKER_HOST"):
        raise RuntimeError("Use the local Docker context without an endpoint override")
    endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not endpoint.startswith(("npipe:////./pipe/", "unix:///")):
        raise RuntimeError("Local Docker only")
    password = secrets.token_hex(16)
    images = {}
    with ExitStack() as cleanup:

        def start(image, port, *options):
            cid = docker(
                "run",
                "--rm",
                "--pull=never",
                "-d",
                "-p",
                f"127.0.0.1::{port}",
                "--label",
                "agenthub.night=a7",
                *options,
                image,
            )
            cleanup.callback(docker, "rm", "-f", cid)
            images[image] = docker("inspect", "--format", "{{.Image}}", cid)
            address = docker("port", cid, str(port))
            if not address.startswith("127.0.0.1:"):
                raise RuntimeError("Expected loopback")
            return address

        db = start("postgres:16-alpine", 5432, "-e", f"POSTGRES_PASSWORD={password}")
        cache = start("redis:7-alpine", 6379)
        dsn = f"postgresql://postgres:{password}@{db}/postgres"
        for _ in range(40):
            try:
                observer = psycopg.connect(dsn, autocommit=True, connect_timeout=2)
                break
            except psycopg.OperationalError:
                time.sleep(0.25)
        else:
            raise TimeoutError("Postgres startup")
        with observer:
            yield (
                dsn.replace("postgresql:", "postgresql+asyncpg:"),
                f"redis://{cache}",
                observer,
                images,
            )


def stats(values):
    ordered = sorted(values)

    def quantile(q):
        return round(ordered[round(q * (len(values) - 1))], 3) if values else None

    return dict(
        n=len(values), p50=quantile(0.5), p95=quantile(0.95), ms=[round(x, 6) for x in values]
    )


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def pg_idle(observer):
    for _ in range(30):
        count = observer.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND pid<>pg_backend_pid() AND backend_type='client backend'"
        ).fetchone()[0]
        if not count:
            return count
        time.sleep(0.01)
    raise RuntimeError("PG connection still open")


async def query(factory):
    async with factory() as session:
        return await session.scalar(text("SELECT pg_backend_pid()"))


def worker(db, observer, arm, n):
    settings = Settings.model_construct(testing=True, database_url=db, process_role="worker")
    runtime = WorkerRuntime()

    async def fresh():
        engine, factory = create_database(db, settings=settings)
        try:
            return await query(factory)
        finally:
            await engine.dispose()

    with asyncio.Runner() as runner:

        def call():
            if arm == "fresh":
                return asyncio.run(fresh())
            if arm == "loop":
                return runner.run(fresh())
            return runtime.run(query, settings=settings)

        try:
            call()
            samples, pids = [], set()
            for _ in range(n):
                start = perf_counter()
                pid = call()
                samples.append(1000 * (perf_counter() - start))
                pids.add(pid)
            check(len(pids) == (1 if arm == "pooled" else n), "Unexpected backend reuse")
            if runtime.engine is not None:
                check(runtime.engine.pool.checkedout() == 0, "Worker pool checkout")
        finally:
            runtime.shutdown()
    return dict(arm=arm, pids=len(pids), pg_remaining=pg_idle(observer), **stats(samples))


def create_fixture_tables(conn):
    tables = set()

    def include(table):
        if table not in tables:
            tables.add(table)
            for fk in table.foreign_keys:
                include(fk.column.table)

    include(AgentRunEvent.__table__)
    include(RunStep.__table__)
    include(CoachBinding.__table__)
    include(CoachRequest.__table__)
    Base.metadata.create_all(conn, tables=list(tables))


async def fixture(factory):
    user, org, ws, cred, profile, agent, av, run = (uuid4() for _ in range(8))
    email = f"{user.hex}@example.invalid"
    async with factory() as session:
        for row in [
            User(
                id=user, email=email, normalized_email=email, password_hash="unused", is_active=True
            ),
            Organization(id=org, name=org.hex, created_by=user),
            Workspace(id=ws, organization_id=org, name=ws.hex),
            ProviderCredential(
                id=cred,
                workspace_id=ws,
                provider="openai",
                name="fixture",
                secret_ciphertext="unused",
                secret_version=1,
            ),
            ModelProfile(
                id=profile,
                workspace_id=ws,
                provider_credential_id=cred,
                model="noop",
                temperature=Decimal(0),
                max_tokens=256,
                timeout_seconds=Decimal(10),
            ),
            Agent(
                id=agent,
                workspace_id=ws,
                name="fixture",
                system_prompt="noop",
                model_profile_id=profile,
            ),
            AgentVersion(
                id=av,
                workspace_id=ws,
                agent_id=agent,
                version_number=1,
                spec_schema_version=1,
                resolved_spec={"schema_version": 1},
                resolved_spec_hash="0" * 64,
                created_by=user,
            ),
            AgentRun(
                id=run,
                workspace_id=ws,
                agent_version_id=av,
                status="RUNNING",
                input_text="a7",
                created_by=user,
                resolved_spec_hash="0" * 64,
            ),
        ]:
            session.add(row)
            await session.flush()
        await session.commit()
    ctx = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="a7", trace_id="a7", user_id=str(user)),
            organization_id=str(org),
            org_role="ADMIN",
        ),
        workspace_id=str(ws),
        workspace_role="ADMIN",
        permissions=frozenset({"agent_run", "workspace_read"}),
    )
    return ctx, ws, av, run


def timings(sent, returned, received):
    expected = list(range(1, len(sent) + 1))
    check(list(received) == expected == list(returned) == list(sent), "Sequence mismatch")
    return {
        "record_to_yield": stats([1000 * (received[i] - sent[i]) for i in expected]),
        "e52": stats(
            [1000 * (received[i] - returned[i]) for i in expected if received[i] >= returned[i]]
        ),
    }


async def trial(db, cache, arm, n, followers=1):
    engine, factory = create_database(db)
    pub, sub = RedisRunEventWakeup(cache), RedisRunEventWakeup(cache)
    wake = arm != "poll"
    reads = []
    try:
        ctx, ws, av, run = await fixture(factory)
        service = AgentRunService(factory, event_wakeup=sub if wake else None)
        recorder = RunEventRecorder(
            factory, workspace_id=ws, run_id=run, event_wakeup=pub if wake else None
        )
        sent, returned = {}, {}

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def count(_conn, _cursor, sql, *args):
            if sql.lstrip().upper().startswith("SELECT"):
                reads.append("agent_run_events" in sql)

        async def produce():
            await asyncio.sleep(0.15)
            for i in range(1, n + 1):
                last = i == n
                item = AgentEvent(
                    sequence=i,
                    type=AgentEventType.RUN_COMPLETED if last else AgentEventType.MESSAGE_STARTED,
                    request_id="a7",
                    run_id=str(run),
                    agent_version_id=str(av),
                    timestamp=datetime.now(UTC),
                    payload={"status": "SUCCEEDED", "output": "done"}
                    if last
                    else {"model_round": i},
                )
                sent[i] = perf_counter()
                await recorder.arecord(item)
                returned[i] = perf_counter()
                if not last:
                    await asyncio.sleep(0.06 if followers == 1 else 0)
            async with factory() as session:
                await session.execute(
                    update(AgentRun)
                    .where(AgentRun.id == run)
                    .values(status="SUCCEEDED", completed_at=datetime.now(UTC))
                )
                await session.commit()
            if wake:
                check(await pub.notify(run, sequence=n), "Terminal notify")

        async def follow():
            received = {}
            async for item in service.attach_stream(
                ctx, run_id=run, poll_seconds=0.25, wakeup_fallback_seconds=2
            ):
                now = perf_counter()
                check(
                    item.sequence not in received and str(item.run_id) == str(run),
                    "Duplicate or foreign",
                )
                received[item.sequence] = now
            return received

        async with asyncio.timeout(7), asyncio.TaskGroup() as group:
            tasks = [group.create_task(follow()) for _ in range(followers)]
            group.create_task(produce())
        check(engine.pool.checkedout() == 0, "Stream checkout")
        return dict(
            arm=arm,
            events=n,
            followers=followers,
            selects=len(reads),
            event_reads=sum(reads),
            deliveries=[timings(sent, returned, t.result()) for t in tasks],
        )
    finally:
        await sub.aclose()
        await pub.aclose()
        await engine.dispose()


async def clients(monitor):
    return len(await monitor.client_list()) - 1


async def settled(monitor):
    for _ in range(25):
        if not await clients(monitor):
            return 0
        await asyncio.sleep(0.01)
    raise RuntimeError("Residual Redis clients")


async def cancellation(cache, monitor, phase, count, guard):
    # Keep references so finalizers cannot mask missing deterministic cleanup.
    run = uuid4()
    ready = asyncio.Queue()
    resources = []

    def make(url):
        client = redis.from_url(url)
        ps = client.pubsub()
        client.pubsub = lambda: ps
        resources.append((ps, client))
        if phase == "ack":

            async def paused(**kwargs):
                ready.put_nowait(True)
                await asyncio.Future()

            ps.get_message = paused
        return client

    async def listen():
        owned = []

        def build(url):
            client = make(url)
            owned.append(resources[-1])
            return client

        bus = RedisRunEventWakeup(cache, client_factory=build)
        try:
            async with bus.subscribe(run) as subscription:
                check(subscription is not None, "Missing subscription")
                ready.put_nowait(True)
                await subscription.wait(timeout_seconds=3)
        finally:
            if guard:
                for ps, client in owned:
                    await ps.aclose()
                    await client.aclose()

    tasks = [asyncio.create_task(listen()) for _ in range(count)]
    try:
        async with asyncio.timeout(3):
            for _ in tasks:
                await ready.get()
            while (await monitor.pubsub_numsub(run_events_channel(run)))[0][1] != count:
                await asyncio.sleep(0.005)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            check(all(t.cancelled() for t in tasks), "Cancellation not propagated")
            await asyncio.sleep(0.1)
            remaining = await clients(monitor)
            subs = (await monitor.pubsub_numsub(run_events_channel(run)))[0][1]
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for ps, client in resources:
            await ps.aclose()
            await client.aclose()
    return dict(
        phase=phase,
        guard=guard,
        n=count,
        open_after_100ms=remaining,
        subscribed_after_100ms=subs,
        after_teardown=await settled(monitor),
    )


async def streams(db, cache, n, k, reverse):
    engine, _ = create_database(db)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(create_fixture_tables)
    finally:
        await engine.dispose()
    async with redis.from_url(cache) as monitor:
        check(await clients(monitor) == 0, "Nonempty Redis")
        arms = ["poll", "wake"]
        if reverse:
            arms.reverse()
        rows = []
        for arm, size, width in [*((a, n, 1) for a in arms), ("burst", 8, k)]:
            row = await trial(db, cache, arm, size, width)
            row["redis_remaining"] = await settled(monitor)
            rows.append(row)
        checks = [
            await cancellation(cache, monitor, phase, k, guard)
            for phase, guard in [("wait", False), ("ack", False), ("ack", True)]
        ]
        return dict(streams=rows, cancellation=checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, choices=(1, 2), default=2)
    parser.add_argument("--samples", type=int, choices=range(20, 33), default=20)
    parser.add_argument("--fanout", type=int, choices=range(2, 7), default=4)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.output.suffix != ".json":
        parser.error("Require a fresh JSON file")
    results = []
    with isolated() as (db, cache, observer, images):
        report = dict(
            start=datetime.now(UTC).isoformat(),
            python=platform.python_version(),
            os=platform.platform(),
            images=images,
            versions={p: version(p) for p in ("SQLAlchemy", "redis", "asyncpg", "psycopg")},
            rounds=results,
        )
        for i in range(args.rounds):
            arms = ["fresh", "loop", "pooled"]
            if i:
                arms.reverse()
            workers = [worker(db, observer, a, args.samples) for a in arms]
            data = asyncio.run(streams(db, cache, args.samples, args.fanout, i))
            results.append(dict(workers=workers, pg_remaining=pg_idle(observer), **data))
    report["end"] = datetime.now(UTC).isoformat()
    with args.output.open("x", encoding="utf8") as file:
        json.dump(report, file, indent=2)


if __name__ == "__main__":
    main()
