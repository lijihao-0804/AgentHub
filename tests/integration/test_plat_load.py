"""Opt-in synthetic load. Run only on fresh disposable loopback services."""

import asyncio
import multiprocessing
import os
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta
from math import ceil
from threading import Timer
from time import perf_counter
from uuid import uuid4

import pytest
from opentelemetry.trace import SpanKind
from redis.asyncio import Redis
from sqlalchemy import text

from packages.core.http.quota import ModelLimits, QuotaError, RedisWorkspaceAdmission
from packages.observability.metrics import MetricsQueryService, refresh_run_metrics
from packages.observability.telemetry import Telemetry, start_operation
from tests.integration import test_plat07_hourly as hourly
from tests.unit import test_provider_http_pooling as pooling
from tests.unit.test_model_gateway_service import context_for

db_factory = hourly.db_factory
migrated_database = hourly.migrated_database
local_tls = pooling.local_tls
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("PLAT_LOAD_DISPOSABLE") != "1", reason="isolated load only"),
]


def report(label, samples, elapsed):
    ordered = sorted(x * 1000 for x in samples)
    n = len(samples)
    print(
        f"{label} n={n} ops/s={n / elapsed:.1f} ms "
        f"p50={ordered[ceil(n * 0.5) - 1]:.3f} p95={ordered[ceil(n * 0.95) - 1]:.3f}"
    )


async def measure(label, workers, iterations, action):
    samples = []

    async def run(worker):
        for i in range(iterations):
            before = perf_counter()
            await action(worker, i)
            samples.append(perf_counter() - before)

    start = perf_counter()
    await asyncio.gather(*(run(w) for w in range(workers)))
    report(label, samples, perf_counter() - start)


@pytest.mark.asyncio
async def test_tls_load(local_tls):
    url, connections = local_tls
    await asyncio.gather(*(pooling._complete(url) for _ in range(4)))

    async def send(worker, i):
        await pooling._complete(url)

    await measure("tls", 4, 16, send)
    print("TLS connections", len(connections))
    assert len(connections) <= 4
    assert sum(map(len, connections)) == 68


def quota_worker(wid, port, barrier):
    async def compete():
        ctx = context_for(wid)
        async with Redis(host="127.0.0.1", port=port, socket_timeout=3) as client:
            await client.ping()
            gate = RedisWorkspaceAdmission(client, ModelLimits(8, 500, 500, 80, 500, "USD"))
            barrier.wait(timeout=60)
            start = perf_counter()
            accepted = 0
            samples = []
            for _ in range(80):
                before = perf_counter()
                try:
                    async with gate.admit(ctx, tokens=1, micros=1):
                        accepted += 1
                except QuotaError as exc:
                    assert exc.code == "WORKSPACE_COST_LIMIT"
                samples.append(perf_counter() - before)
            return accepted, samples, start, perf_counter()

    return asyncio.run(compete())


def test_redis_processes():
    wid = uuid4()
    port = int(os.environ["PLAT04_DISPOSABLE_REDIS_PORT"])
    ctx = multiprocessing.get_context("spawn")
    with ctx.Manager() as manager, ProcessPoolExecutor(4, mp_context=ctx) as pool:
        barrier = manager.Barrier(4)
        jobs = [pool.submit(quota_worker, wid, port, barrier) for _ in range(4)]
        results = [job.result(timeout=90) for job in jobs]
    counts, timings, starts, ends = zip(*results, strict=True)
    report("quota", sum(timings, []), max(ends) - min(starts))
    assert sum(counts) == 80


def test_collector():
    config = """receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  debug:
    verbosity: detailed
    sampling_initial: 1000
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [debug]
"""

    host = (
        "npipe:////./pipe/dockerDesktopLinuxEngine"
        if sys.platform == "win32"
        else "unix:///var/run/docker.sock"
    )

    def docker(*args):
        return subprocess.check_output(
            ["docker", "--host", host, *args], stderr=subprocess.STDOUT, text=True
        ).strip()

    cid = docker(
        "run",
        "--pull=never",
        "-d",
        "--name",
        "pl" + uuid4().hex,
        "-p",
        "127.0.0.1::4318",
        "-e",
        "CONFIG=" + config,
        "otel/opentelemetry-collector:0.120.0",
        "--config=env:CONFIG",
    )
    try:
        with subprocess.Popen(
            ["docker", "--host", host, "logs", "-f", cid],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as startup:
            timeout = Timer(20, startup.kill)
            timeout.start()
            try:
                for line in startup.stdout:
                    if "Everything is ready" in line:
                        break
                else:
                    pytest.fail(docker("logs", cid)[:1500])
            finally:
                timeout.cancel()
                startup.terminate()
        port = int(docker("port", cid, "4318/tcp").split(":")[-1])
        runtime = Telemetry(endpoint=f"http://127.0.0.1:{port}")
        before = perf_counter()
        try:
            for _ in range(256):
                with runtime.root("api.request", {}, SpanKind.SERVER):
                    with start_operation("model.generate"):
                        pass
            assert runtime.provider.force_flush()
        finally:
            runtime.close()
        print("OTLP 512 spans through flush seconds", perf_counter() - before)
        docker("stop", cid)
        logs = docker("logs", cid)
        assert logs.count("api.request") == logs.count("model.generate") == 256, logs[:800]
    finally:
        docker("rm", "-f", cid)


@pytest.mark.asyncio
async def test_trigger_and_read_load(db_factory):
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=1)
    async with db_factory() as session:
        base = await hourly._seed(session, label=f"plat-load-{uuid4().hex}")
        wid = base["workspace_id"]
        ids = []
        for _ in range(128):
            row = await hourly._add_run(session, base, status="SUCCEEDED", created_at=start)
            ids.append(row.id)
        await session.commit()
        # Identical UPDATE on two unindexed temp copies. No changes to deployed triggers.
        async with session.begin():
            for name in ("baseline", "triggered"):
                await session.execute(
                    text(
                        f"CREATE TEMP TABLE {name} ON COMMIT DROP AS "
                        "SELECT * FROM agent_runs WHERE workspace_id=:w"
                    ),
                    {"w": wid},
                )
            await session.execute(
                text("""
                CREATE TRIGGER measure AFTER UPDATE OF total_tokens ON triggered
                FOR EACH ROW EXECUTE FUNCTION invalidate_run_metrics_hourly()
            """)
            )
            for name in ("baseline", "triggered"):
                stmt = text(f"UPDATE {name} SET total_tokens=total_tokens+1")

                async def batch(worker, i, stmt=stmt):
                    assert (await session.execute(stmt)).rowcount == 128

                await measure(name, 1, 40, batch)

    service = MetricsQueryService(db_factory, hourly_workspaces=(wid,))
    ctx = hourly._read_context(base)

    async def update(worker, i):
        async with db_factory.begin() as session:
            await session.execute(
                text("""
                UPDATE agent_runs SET status=:s WHERE id=:id
            """),
                {"s": "FAILED" if i % 2 == 0 else "SUCCEEDED", "id": ids[worker]},
            )

    published = []

    async def refresh(worker, i):
        async with db_factory.begin() as session:
            published.append(await refresh_run_metrics(session, wid, start=start, end=end))

    async def read(worker, i):
        result = await service.summary(ctx, start=start, end=end)
        runs = result["finished_runs"]
        assert runs["denominator"] == result["latency"]["sample_count"] == 128
        assert runs["succeeded"] == result["cost"]["successful_cost_denominator"]

    await refresh(0, 0)
    await read(0, 0)
    await measure("covered", 2, 12, read)
    await asyncio.gather(
        measure("write", 3, 64, update),
        measure("refresh", 2, 64, refresh),
        measure("mixed-read", 3, 24, read),
    )
    await update(0, 0)
    await measure("live", 2, 12, read)
    await refresh(0, 0)
    print("published hours", sum(published))
    assert published[-1] == 1
    await hourly.compare(db_factory, base, start, end)
