"""Benchmark hourly metrics on disposable local PostgreSQL 16 only."""

import argparse
import asyncio
import json
import os
import subprocess
from contextlib import chdir, contextmanager
from datetime import UTC, datetime, timedelta
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Timer
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

ROOT = Path(__file__).resolve().parents[1]
OLD = "0095_online_policy_publication"
NEW = "0096_metrics_update_guard"
H = timedelta(hours=1)


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def local_docker():
    def cli(*args):
        return subprocess.check_output(["docker", *args], text=True, timeout=20).strip()

    context = cli("context", "show")
    host = cli("context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}")
    check(host.startswith(("unix:///", "npipe:////./pipe/")), "Local Docker socket required")
    return ["docker", "--host", host]


def wait_ready(cli, cid):
    # The official image starts a temporary server before the final TCP listener.
    with subprocess.Popen(
        [*cli, "logs", "-f", cid],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    ) as logs:
        timeout = Timer(60, logs.kill)
        timeout.start()
        try:
            initialized = False
            for line in logs.stdout:
                if "PostgreSQL init process complete" in line:
                    initialized = True
                if initialized and "database system is ready to accept connections" in line:
                    return
            raise RuntimeError("Temporary PostgreSQL did not become ready in 60s")
        finally:
            timeout.cancel()
            logs.terminate()


@contextmanager
def disposable_database(*, concurrent=False):
    cli = local_docker()
    name = "ahmetrics" + uuid4().hex
    label = "agenthub.metrics.benchmark=" + name
    password = uuid4().hex
    env = {**os.environ, "POSTGRES_PASSWORD": password}

    def docker(*args):
        return subprocess.check_output([*cli, *args], env=env, text=True, timeout=60).strip()

    network = docker("network", "create", "--label", label, name)
    try:
        cid = docker(
            "create",
            "--pull=never",
            "--network",
            network,
            *(("--cpus=2", "--memory=1536m") if concurrent else ()),
            "--rm",
            "--name",
            name,
            "--label",
            label,
            "-p",
            "127.0.0.1::5432",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_DB=" + name,
            "postgres:16-alpine",
        )
        docker("start", cid)
        wait_ready(cli, cid)
        address, port = docker("port", cid, "5432/tcp").rsplit(":", 1)
        check(address == "127.0.0.1", "Unexpected port binding")
        yield f"postgresql+asyncpg://postgres:{password}@127.0.0.1:{int(port)}/{name}"
    finally:
        # Also cover interruption during create, before the ID is returned.
        owned = docker(
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            "label=" + label,
            "--filter",
            "name=^/" + name + "$",
        ).splitlines()
        for container in owned:
            docker("rm", "-f", "-v", container)
        docker("network", "rm", network)
        check(not docker("ps", "-aq", "--filter", "label=" + label), "Container cleanup failed")


def report(key, times, elapsed=None):
    n = len(times)
    t = sorted(x * 1000 for x in times)
    print(
        key,
        n,
        "ops/s",
        round(n / (elapsed or sum(times)), 2),
        "ms p50/p95",
        round(t[ceil(n * 0.5) - 1], 3),
        round(t[ceil(n * 0.95) - 1], 3),
        "max",
        round(t[-1], 3),
        flush=True,
    )


def verify_snapshot(result, rows, lower, upper):
    check(result["finished_runs"]["denominator"] == rows, "run count drift")
    tokens = result["usage"]["total_tokens"]
    batches, remainder = divmod(tokens - rows * 20, 1000)
    check(not remainder and lower <= batches <= upper, "stale or partial batch")
    check(result["usage"]["avg_tokens_per_run"] == tokens / rows, "inconsistent average")
    return batches


async def contention(engine, db, cfg, rows, w, start, refresh, covered, direct, reads):
    async def update(delta):
        async with db.begin() as session:
            result = await session.execute(
                text("""
                    UPDATE agent_runs SET total_tokens=total_tokens+:d
                    WHERE workspace_id=:w AND started_at>=:a AND started_at<:b
                """),
                dict(w=w, a=start, b=start + timedelta(seconds=300), d=delta),
            )
            check(result.rowcount == 1000, "unexpected write size")

    # Exercise actual trigger DDL while a separate transaction holds a writer lock.
    async with db.begin() as session:
        await session.execute(text("LOCK TABLE agent_runs IN ROW EXCLUSIVE MODE"))
        with patch.dict(os.environ, PGOPTIONS="-c lock_timeout=300ms"):
            before = perf_counter()
            try:
                command.upgrade(cfg, NEW)
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != "55P03":
                    raise
                print("expected DDL lock timeout 55P03 ms", round(1000 * (perf_counter() - before)))
            else:
                raise RuntimeError("DDL did not contend")
        check(
            await session.scalar(text("SELECT version_num FROM alembic_version")) == OLD,
            "DDL rollback",
        )

    check(await refresh() == rows // 10000, "initial coverage")
    for phase, migrate, target in [
        ("upgrade", command.upgrade, NEW),
        ("rollback", command.downgrade, OLD),
        ("reapply", command.upgrade, NEW),
    ]:
        migrate(cfg, target)
        await update(0)
        filled = await refresh()
        print(phase, "same-value holes", filled)
        check(filled == int(target == OLD), "wrong trigger behavior")

    samples = {key: [] for key in ("reader", "writer", "refresh")}
    failures = 0
    committed = 0
    attempts = 0
    filled = 0
    observed = []
    stop = asyncio.Event()
    barrier = asyncio.Barrier(5)
    coverage = []
    lock_samples = []

    async def monitor():
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await barrier.wait()
            while not stop.is_set():
                waiting = await conn.scalar(
                    text("""
                    SELECT count(*) FROM pg_locks
                    WHERE NOT granted AND locktype='advisory'
                      AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                """)
                )
                lock_samples.append(waiting)
                await asyncio.sleep(0.1)

    def failed(context):
        nonlocal failures
        failures += 1

    async def worker(key, action, pause):
        nonlocal committed, attempts, filled
        await barrier.wait()
        while not stop.is_set():
            lower = committed
            prior_refreshes = len(samples["refresh"])
            if key == "writer":
                attempts += 1
            before = perf_counter()
            result = await action()
            samples[key].append(perf_counter() - before)
            if key == "reader":
                observed.append(verify_snapshot(result, rows, lower, attempts))
                coverage.append((committed - lower, len(samples["refresh"]) - prior_refreshes))
                if len(observed) >= reads and filled and committed:
                    stop.set()
            elif key == "writer":
                committed += 1
            else:
                filled += result
            if pause:
                await asyncio.sleep(pause)

    event.listen(engine.sync_engine, "handle_error", failed)
    begin = perf_counter()
    try:
        async with asyncio.timeout(300), asyncio.TaskGroup() as group:
            group.create_task(monitor())
            group.create_task(worker("reader", covered, 0))
            group.create_task(worker("writer", lambda: update(1), 0.08))
            for _ in range(2):
                group.create_task(worker("refresh", refresh, 0.03))
    finally:
        elapsed = perf_counter() - begin
        event.remove(engine.sync_engine, "handle_error", failed)
        print(
            "seconds",
            round(elapsed, 3),
            "failed statements",
            failures,
            "hours filled",
            filled,
            "observed batches",
            observed,
        )
        print("per read (commits, refresh calls)", coverage)
        print(
            "advisory wait positive samples / total, peak waiters",
            sum(x > 0 for x in lock_samples),
            len(lock_samples),
            max(lock_samples, default=0),
        )
        print("zero-fill refreshes", len(samples["refresh"]) - filled)
        for key, times in samples.items():
            if times:
                report(key, times, elapsed)
    check(not failures and committed and filled, "insufficient successful competition")
    async with db() as session:
        deadlocks = await session.scalar(
            text("SELECT deadlocks FROM pg_stat_database WHERE datname=current_database()")
        )
        print("database deadlocks", deadlocks)
    check(attempts == committed, "incomplete writer")
    print("drain hours filled", await refresh())
    check(await refresh() == 0, "refresh did not converge")
    result = await covered()
    verify_snapshot(result, rows, committed, committed)
    check(result == await direct(), "converged summary differs from direct")
    print("converged rows", rows, "tokens", result["usage"]["total_tokens"])


async def benchmark(engine, db, cfg, rows, concurrent=False, reads=5):
    from packages.observability.metrics import (
        _COSTS,
        _HOURLY_SUMMARY,
        _LATENCY,
        _SUMMARY,
        MetricsQueryService,
        _hourly_sql,
        refresh_run_metrics,
    )
    from tests.integration.test_plat07_hourly import _read_context, _seed

    plans = {}
    command.upgrade(cfg, OLD)
    async with db() as s:
        base = await _seed(s, label="scale-" + uuid4().hex)
    w = base["workspace_id"]
    ctx = _read_context(base)
    params = dict(w=w, v=base["version"].id, u=base["user"].id)
    direct = MetricsQueryService(db, hourly_workspaces=())
    hourly = MetricsQueryService(db, hourly_workspaces=(w,))
    statements = []

    def capture(conn, cursor, stmt, args, context, many):
        if "agent_runs" in stmt or "run_metrics_hourly" in stmt:
            statements.append((stmt, args))

    async def plan(key, action, expected_calls=None):
        statements.clear()
        event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            result = await action()
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture)
        calls = None
        async with engine.connect() as c:
            for i, (stmt, args) in enumerate(statements):
                if "agent_runs" in stmt:
                    if "INSERT INTO run_metrics_hourly" in stmt:
                        await c.execute(
                            text("DELETE FROM run_metrics_hourly WHERE workspace_id=:w"), dict(w=w)
                        )
                    p = await c.exec_driver_sql(
                        "EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) " + stmt, args
                    )
                    explanation = p.scalar()[0]
                    plans[key + str(i)] = explanation
                    if "UPDATE agent_runs" in stmt:
                        calls = sum(
                            t["Calls"]
                            for t in explanation["Triggers"]
                            if t["Trigger Name"].startswith("invalidate_run_metrics_hourly")
                        )
                        print(key, "invalidation calls", calls)
            await c.rollback()
        if expected_calls is not None:
            check(
                calls == expected_calls,
                f"{key}: expected {expected_calls} trigger calls, got {calls}",
            )
        return result

    async def timed(key, fn, n, expected=None):
        times = []
        for _ in range(n):
            before = perf_counter()
            result = await fn()
            times.append(perf_counter() - before)
            if expected is not None:
                check(result == expected, key)
        report(key, times)
        return result

    stages = [(0, 10), (10, 100)] if rows == 1_000_000 and not concurrent else [(0, rows // 10_000)]
    start_hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - 101 * H
    for lo, hi in stages:
        end = start_hour + hi * H
        prefix = str(hi * 10000) + " "
        for i in range(lo, hi):
            start = perf_counter()
            async with db.begin() as s:
                await s.execute(
                    text("""
                    INSERT INTO agent_runs(id,workspace_id,agent_version_id,status,input_text,
                        created_by,
                        started_at,completed_at,total_tokens,total_cost_amount,
                        cost_currency,cost_is_estimate)
                    SELECT gen_random_uuid(),:w,:v,'SUCCEEDED','synthetic',:u,t,
                           t+(n%1000)*interval '1 millisecond',20,0.01,'USD',false
                    FROM (SELECT n,CAST(:stamp AS timestamptz)+n*interval '300 milliseconds' t
                          FROM generate_series(0,9999) n) q
                """),
                    dict(params, stamp=start_hour + i * H),
                )
            if (i + 1) % 10 == 0:
                print("loaded", i + 1, "x10k; last batch seconds", round(perf_counter() - start, 3))
        async with db.begin() as s:
            await s.execute(text("ANALYZE agent_runs"))
            print("bytes", await s.scalar(text("SELECT pg_total_relation_size('agent_runs')")))

        async def read(service, end=end):
            return await service.summary(ctx, start=start_hour, end=end)

        async def refresh(end=end):
            async with db.begin() as s:
                return await refresh_run_metrics(s, w, start=start_hour, end=end, batch_hours=100)

        async def clear():
            async with db.begin() as s:
                await s.execute(
                    text("DELETE FROM run_metrics_hourly WHERE workspace_id=:w"), dict(w=w)
                )

        await clear()
        if concurrent:
            await contention(
                engine,
                db,
                cfg,
                rows,
                w,
                start_hour,
                refresh,
                lambda: read(hourly),
                lambda: read(direct),
                reads,
            )
            return plans
        expected = await plan(prefix + "direct", lambda: read(direct))
        check(
            expected["finished_runs"]["denominator"] == hi * 10000, prefix + "unexpected run count"
        )
        print("latency", expected["latency"])
        check(
            await plan(prefix + "gaps", lambda: read(hourly)) == expected,
            prefix + "gap summary differs from direct",
        )
        check(
            await plan(prefix + "refresh", refresh) == hi, prefix + "initial refresh missed hours"
        )
        check(
            await plan(prefix + "covered", lambda: read(hourly)) == expected,
            prefix + "covered summary differs from direct",
        )
        times = []
        for _ in range(5):
            await clear()
            t = perf_counter()
            check(await refresh() == hi, prefix + "refresh missed hours")
            times.append(perf_counter() - t)
        report(prefix + "refresh", times)
        for key, service in [("covered", hourly), ("direct", direct), ("gaps", hourly)]:
            if key == "gaps":
                await clear()
            await timed(prefix + key, lambda service=service: read(service), 5, expected)
            if service is hourly:
                metrics = f"SELECT * FROM ({_SUMMARY}) totals CROSS JOIN ({_LATENCY}) latency"
                queries = [[metrics, _COSTS], [_HOURLY_SUMMARY]]
                durations = [[], []]
                for repeat in range(6):
                    outputs = [{}, {}]
                    for index in (repeat % 2, 1 - repeat % 2):
                        t = perf_counter()
                        async with db() as s:
                            for q in queries[index]:
                                result = await s.execute(_hourly_sql(q, w, start_hour, end))
                                outputs[index].update(result.mappings().one())
                        durations[index].append(perf_counter() - t)
                    check(outputs[0] == outputs[1], key + " split/merged mismatch")
                report(prefix + key + " split SQL", durations[0])
                report(prefix + key + " merged SQL", durations[1])
        await refresh()
        for rev in ("old", "new", "rollback", "again"):
            if rev != "old":
                if rev == "rollback":
                    command.downgrade(cfg, OLD)
                else:
                    command.upgrade(cfg, NEW)
            for mode, delta in [("same", 0), ("changed", 1)]:

                async def update(delta=delta):
                    async with db.begin() as s:
                        result = await s.execute(
                            text("""
                            UPDATE agent_runs SET total_tokens=total_tokens+:d
                            WHERE workspace_id=:w AND started_at>=:a AND started_at<:b
                        """),
                            dict(w=w, a=start_hour, b=start_hour + timedelta(seconds=300), d=delta),
                        )
                        check(result.rowcount == 1000, "expected 1,000 updated rows")

                key = prefix + rev + " " + mode
                invalidates = bool(delta) or rev in ("old", "rollback")
                await plan(key, update, 1000 if invalidates else 0)
                async with db() as s:
                    seen = await s.scalar(
                        text("SELECT count(*) FROM run_metrics_hourly WHERE workspace_id=:w"),
                        dict(w=w),
                    )
                    check(seen == hi - int(invalidates), key + " coverage")
                await timed(key, update, 20)
                await refresh()
            check(
                await read(hourly) == await read(direct),
                prefix + "post-update summary differs from direct",
            )
        if hi != stages[-1][1]:
            command.downgrade(cfg, OLD)
    return plans


async def run(url, rows, concurrent=False, reads=5):
    from packages.core.config.settings import get_settings
    from packages.core.database import create_database

    get_settings.cache_clear()
    try:
        check(get_settings().database_url == url, "Unexpected Alembic database target")
        cfg = Config()
        cfg.set_main_option("script_location", str(ROOT / "migrations").replace("%", "%%"))
        engine, db = create_database(url, command_timeout=180)
        try:
            return await benchmark(engine, db, cfg, rows, concurrent, reads)
        finally:
            await engine.dispose()
    finally:
        get_settings.cache_clear()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--rows",
        type=int,
        choices=(10_000, 100_000, 1_000_000),
        default=10_000,
        help="Target row count. The sequential million-row run also measures 100000 rows.",
    )
    parser.add_argument("--plans", type=Path, help="Write EXPLAIN JSON to a new file")
    parser.add_argument(
        "--concurrent", action="store_true", help="Run only contention checks at target scale"
    )
    parser.add_argument(
        "--reads", type=int, help="Minimum concurrent full-window reads (default 5)"
    )
    args = parser.parse_args(argv)
    if args.reads is not None and (not args.concurrent or args.reads < 1):
        parser.error("--reads requires --concurrent and a positive integer")
    if args.reads is None:
        args.reads = 5
    if args.concurrent and args.plans:
        parser.error("--plans requires sequential mode")
    if args.plans and (args.plans.exists() or not args.plans.parent.is_dir()):
        parser.error("--plans requires a new filename in an existing directory")
    return args


def main():
    args = parse_args()
    # Keep dotenv discovery and any incidental test-helper output outside the checkout.
    with (
        disposable_database(concurrent=args.concurrent) as url,
        TemporaryDirectory() as directory,
        chdir(directory),
    ):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("AGENTHUB_", "PG"))}
        env["AGENTHUB_DATABASE_URL"] = url
        with patch.dict(os.environ, env, clear=True):
            plans = asyncio.run(run(url, args.rows, args.concurrent, args.reads))
    if args.plans:
        with args.plans.open("x", encoding="utf-8") as stream:
            json.dump(plans, stream, indent=2)
    print("Benchmark checks passed and temporary PostgreSQL removed.")


if __name__ == "__main__":
    main()
