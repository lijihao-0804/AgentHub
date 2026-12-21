"""Opt in with AGENTHUB_RUN_MCP_LOAD=1 and a cached local redis:7-alpine image."""

import asyncio
import multiprocessing
import os
import socket
import ssl
import subprocess
import sys
import time
from collections import Counter
from statistics import median
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import pytest
from redis.asyncio import Redis

from packages.mcp.production import close_production_mcp_clients
from packages.mcp.runtime import McpToolExecutor
from packages.tools.contracts import ToolEffect, ToolSourceKind
from tests.support.settings import declared_settings
from tests.unit.test_mcp_client_pool import LocalServer

LIMIT = 4


def _executor(url, **settings):
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.execute = AsyncMock()
    config = declared_settings(
        testing=True, environment="test", mcp_allow_private_targets=True, **settings
    )
    executor = McpToolExecutor(factory, settings=config)

    async def write(ws, conn):
        record = SimpleNamespace(
            id=conn,
            endpoint_url=url,
            auth_type="NONE",
            enabled=True,
            write_strategy={"forward_idempotency_key": True},
        )
        session.execute.return_value.first = MagicMock(return_value=record)
        tool = SimpleNamespace(
            source_kind=ToolSourceKind.MCP,
            effect=ToolEffect.WRITE,
            revision_id=uuid4(),
            mcp_tool_name="echo",
            mcp_connection_id=conn,
            mcp_output_schema=None,
            timeout_seconds=5,
        )
        key = uuid4().hex
        start = time.perf_counter()
        result = await executor.execute_write(
            SimpleNamespace(workspace_id=ws), tool, {}, idempotency_key=key
        )
        return key, result.status, result.failure_code, start, time.perf_counter()

    return write


def _worker(pipe, url, redis_url):
    async def run():
        write = _executor(
            url, redis_url=redis_url, mcp_connection_qps=LIMIT, mcp_connection_qps_backend="redis"
        )
        try:
            pipe.send(os.getpid())
            while command := await asyncio.to_thread(pipe.recv):
                ws, conn, count = command
                pipe.send([await write(ws, conn) for _ in range(count)])
        finally:
            await close_production_mcp_clients()

    asyncio.run(run())


def _docker(*args):
    host = (
        "npipe:////./pipe/dockerDesktopLinuxEngine"
        if sys.platform == "win32"
        else "unix:///var/run/docker.sock"
    )
    return subprocess.check_output(["docker", "--host", host, *args], timeout=30, text=True).strip()


@pytest.fixture
def redis_instance():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    container = _docker(
        "run",
        "-d",
        "--pull=never",
        "--name",
        "agenthub-mcp-" + uuid4().hex,
        "-p",
        f"127.0.0.1:{port}:6379",
        "redis:7-alpine",
        "redis-server",
        "--save",
        "",
        "--appendonly",
        "no",
    )
    try:
        for _ in range(50):
            try:
                if _docker("exec", container, "redis-cli", "ping") == "PONG":
                    break
            except subprocess.CalledProcessError:
                pass
            time.sleep(0.1)
        else:
            pytest.fail("Disposable Redis did not start")
        yield container, f"redis://127.0.0.1:{port}/0"
    finally:
        _docker("rm", "-fv", container)


@pytest.mark.skipif(os.getenv("AGENTHUB_RUN_MCP_LOAD") != "1", reason="local Docker opt-in")
@pytest.mark.asyncio
async def test_process_load(redis_instance):
    container, redis_url = redis_instance
    ctx = multiprocessing.get_context("spawn")
    peer = LocalServer()
    pipes, workers = [], []
    ws, conn = uuid4(), uuid4()
    sent = []

    async def receive():
        return await asyncio.wait_for(
            asyncio.gather(*(asyncio.to_thread(p.recv) for p in pipes)), 60
        )

    async def burst(
        label, workspace=ws, connection=conn, count=20, allowed=LIMIT, refusal="MCP_RATE_LIMIT"
    ):
        for pipe in pipes:
            pipe.send((workspace, connection, count))
        rows = [row for batch in await receive() for row in batch]
        elapsed = max(r[4] for r in rows) - min(r[3] for r in rows)
        ms = sorted((r[4] - r[3]) * 1000 for r in rows)
        outcomes = Counter((r[1], r[2]) for r in rows)
        print(
            f"{label} {outcomes} {len(rows) / elapsed:.1f} attempts/s "
            f"median={median(ms):.2f}ms max={max(ms):.2f}ms",
            flush=True,
        )
        assert outcomes == Counter(
            {("SUCCEEDED", None): allowed, ("FAILED", refusal): len(rows) - allowed}
        )
        sent.extend(r[0] for r in rows if r[1] == "SUCCEEDED")
        check_wire()
        return rows

    def check_wire():
        assert Counter(sent) == Counter(
            h["x-agenthub-idempotency-key"] for m, h in peer.requests if m == "tools/call"
        )

    async with await asyncio.start_server(peer.handle, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"
        try:
            for _ in range(3):
                parent, child = ctx.Pipe()
                worker = ctx.Process(target=_worker, args=(child, url, redis_url))
                worker.start()
                child.close()
                workers.append(worker)
                pipes.append(parent)
            assert len(set(await receive())) == 3
            await burst("warm", uuid4(), count=1, allowed=3)
            # Straddle a Redis wall-clock second to catch fixed-window counters.
            async with Redis.from_url(redis_url) as clock:
                _, micros = await clock.time()
                await asyncio.sleep((0.75 - micros / 1e6) % 1)
                before = await clock.time()
                first = await burst("shared")
                await asyncio.sleep(0.4)
                second = await burst("overlap", allowed=0)
                after = await clock.time()
                assert after[0] == before[0] + 1
                assert after[1] < before[1]

            assert max(r[4] for r in second) - min(r[3] for r in first) < 1
            await burst("workspace", uuid4())
            await burst("connection", ws, uuid4())
            await asyncio.sleep(1.05)
            await burst("refill")
            await asyncio.to_thread(_docker, "stop", container)
            before_outage = len(peer.requests)
            await burst("down", count=2, allowed=0, refusal="MCP_RATE_LIMIT_UNAVAILABLE")
            assert len(peer.requests) == before_outage
            await asyncio.to_thread(_docker, "start", container)
            assert (
                await asyncio.to_thread(_docker, "exec", container, "redis-cli", "ping") == "PONG"
            )
            await burst("reconnected")
        finally:
            for pipe in pipes:
                try:
                    pipe.send(None)
                except OSError:
                    pass
                pipe.close()
            for worker in workers:
                await asyncio.to_thread(worker.join, 10)
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
        assert all(w.exitcode == 0 for w in workers)
        check_wire()


@pytest.mark.asyncio
async def test_production_tls_pool(tmp_path, monkeypatch):
    from tests.unit.test_provider_http_pooling import _tls

    with monkeypatch.context() as scoped:
        tls = _tls(tmp_path, scoped)

    def trusted(**kwargs):
        assert kwargs == {"verify": True, "trust_env": False}
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=str(tmp_path / "local.pem"))
        return context

    monkeypatch.setattr(httpx2, "create_ssl_context", trusted)
    peer = LocalServer()
    ws, conn = uuid4(), uuid4()
    async with await asyncio.start_server(peer.handle, "127.0.0.1", 0, ssl=tls) as server:
        write = _executor(f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp")
        try:
            rows = [await write(ws, conn) for _ in range(5)]
            assert all(row[1] == "SUCCEEDED" for row in rows), (rows, peer.sockets)
        finally:
            await close_production_mcp_clients()
        await asyncio.wait_for(peer.closed.wait(), 5)
    calls = [sock for method, sock in peer.sockets if method == "tools/call"]
    assert len(calls) == 5 and len(set(calls)) == 1
    assert sum(m == "initialize" for m, _ in peer.requests) == 1
    assert [h["x-agenthub-idempotency-key"] for m, h in peer.requests if m == "tools/call"] == [
        row[0] for row in rows
    ]
