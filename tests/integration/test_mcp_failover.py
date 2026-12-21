"""Synthetic failover on two disposable Redis servers and loopback MCP."""

import asyncio
import os
from collections import Counter
from contextlib import ExitStack
from time import perf_counter
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from redis.exceptions import NoPermissionError

from packages.mcp.production import close_production_mcp_clients
from packages.mcp.rate_limit import RATE_LIMIT, RATE_UNAVAILABLE, RedisRateLimit
from tests.integration.test_mcp_process_load import LIMIT, _docker, _executor
from tests.unit.test_mcp_client_pool import LocalServer

READY = "agenthub:mcp:qps:v1:ready"
FENCE = "agenthub:mcp:qps:v1:recovery"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [NoPermissionError("INFO denied"), TimeoutError()])
async def test_guarded_refuses_without_retry(monkeypatch, error):
    evaluate = AsyncMock(side_effect=error)
    monkeypatch.setattr(Redis, "eval", evaluate)
    peer = LocalServer()
    async with await asyncio.start_server(peer.handle, "127.0.0.1", 0) as server:
        write = _executor(
            f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp",
            redis_url="redis://127.0.0.1:1/0",
            mcp_connection_qps=LIMIT,
            mcp_connection_qps_backend="redis-guarded",
        )
        try:
            _, status, code, *_ = await write(uuid4(), uuid4())
            assert (status, code) == ("FAILED", RATE_UNAVAILABLE)
            evaluate.assert_awaited_once()
            assert READY in evaluate.await_args.args
            assert not peer.requests
        finally:
            await close_production_mcp_clients()


def _url(node):
    host, port = _docker("port", node, "6379/tcp").split(":")
    assert host == "127.0.0.1" and port.isdecimal()
    return f"redis://127.0.0.1:{port}/0"


@pytest.fixture
def pair():
    with ExitStack() as cleanup:
        prefix = "ah-mcp4-" + uuid4().hex
        link = _docker("network", "create", "--internal", prefix)
        cleanup.callback(_docker, "network", "rm", link)
        nodes = []
        for suffix in ("a", "b"):
            name = prefix + suffix
            net = _docker("network", "create", name)
            cleanup.callback(_docker, "network", "rm", net)
            node = _docker(
                "run",
                "-d",
                "--pull=never",
                "--name",
                name,
                "--network",
                net,
                "-p",
                "127.0.0.1::6379",
                "redis:7-alpine",
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
                "--repl-diskless-sync-delay",
                "0",
            )
            cleanup.callback(_docker, "rm", "-fv", node)
            _docker("network", "connect", link, node)
            nodes.append(node)
        yield link, prefix + "a", *nodes


async def cut_replication(link, old, b):
    _docker("network", "disconnect", link, old)
    # Remove a half-open replication socket after the network cut.
    await b.execute_command("CLIENT", "KILL", "TYPE", "master")
    async with asyncio.timeout(10):
        while (await b.info("replication"))["master_link_status"] != "down":
            await asyncio.sleep(0.05)


class DropReply(LocalServer):
    drop = False

    async def handle(self, reader, writer):
        send = writer.write

        def intercept(data):
            if self.drop and self.requests[-1][0] == "tools/call":
                self.drop = False
                writer.close()
            else:
                send(data)

        writer.write = intercept
        await super().handle(reader, writer)


async def contention(url, expected, guarded):
    clients = [RedisRateLimit(url) for _ in range(8)]
    ws, conn = uuid4(), uuid4()
    start = perf_counter()
    try:
        replies = await asyncio.gather(
            *(c.admit(ws, conn, LIMIT, guarded=guarded) for c in clients)
        )
        elapsed = perf_counter() - start
        print("independent pools", Counter(replies), round(elapsed * 1000, 2), "ms")
        assert elapsed < 1
        assert Counter(replies) == expected
    finally:
        await asyncio.gather(*(c.aclose() for c in clients))


@pytest.mark.skipif(os.getenv("AGENTHUB_RUN_MCP_FAILOVER") != "1", reason="local Docker opt-in")
@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["redis-guarded", "redis"])
async def test_failover(pair, backend):
    print("backend", backend)
    guarded = backend == "redis-guarded"
    link, name, old, new = pair
    first, second = _url(old), _url(new)
    peer = DropReply()
    ws, conn = uuid4(), uuid4()
    sent = []

    async def burst(write, count, failure=None):
        rows = [await write(ws, conn) for _ in range(count)]
        print(
            "writes",
            Counter(r[1:3] for r in rows),
            "max ms",
            round(max(r[4] - r[3] for r in rows) * 1000, 2),
        )
        for key, status, code, *_ in rows:
            assert (status, code) == ("FAILED" if failure else "SUCCEEDED", failure)
            if not failure:
                sent.append(key)
        check()

    def check():
        actual = [h["x-agenthub-idempotency-key"] for m, h in peer.requests if m == "tools/call"]
        assert Counter(actual) == Counter(sent)
        print("wire cumulative", len(actual))

    async with (
        Redis.from_url(first) as a,
        Redis.from_url(second) as b,
        await asyncio.start_server(peer.handle, "127.0.0.1", 0) as server,
    ):
        endpoint = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/mcp"

        def client(url):
            return _executor(
                endpoint,
                redis_url=url,
                mcp_connection_qps=LIMIT,
                mcp_connection_qps_backend=backend,
            )

        try:
            await b.execute_command("REPLICAOF", name, 6379)
            before, after = client(first), client(second)
            if guarded:
                await burst(before, 1, RATE_UNAVAILABLE)
            old_id = (await a.info("server"))["run_id"]
            await a.set(READY, old_id)
            await a.set("probe", "synced")
            async with asyncio.timeout(20):
                while await b.get("probe") != b"synced":
                    await asyncio.sleep(0.05)
            normal = Counter({None: LIMIT, RATE_LIMIT: 8 - LIMIT})
            assert await b.get(READY) == old_id.encode()
            await contention(first, normal, guarded)
            await burst(before, 1)
            await burst(after, 1, RATE_UNAVAILABLE)
            await cut_replication(link, old, b)
            conn = uuid4()
            start = perf_counter()
            await burst(before, LIMIT)
            await burst(before, 1, RATE_LIMIT)
            assert not await b.exists(f"agenthub:mcp:qps:v1:{ws.hex}:{conn.hex}")
            await b.execute_command("REPLICAOF", "NO", "ONE")
            if guarded:
                assert await b.get(READY) == old_id.encode()
                await burst(after, LIMIT, RATE_UNAVAILABLE)
                assert not await b.exists(f"agenthub:mcp:qps:v1:{ws.hex}:{conn.hex}")
            else:
                await burst(after, LIMIT)
                await burst(after, 1, RATE_LIMIT)
            elapsed = perf_counter() - start
            print("promotion", len(sent) - 1, "calls in", round(elapsed * 1000, 2), "ms")
            assert elapsed < 1

            # Fence both writable histories before reopening any traffic.
            for db in (a, b):
                await db.zadd(FENCE, {"incident": 0})
            conn = uuid4()
            await burst(before, 1, RATE_UNAVAILABLE)
            await burst(after, 1, RATE_UNAVAILABLE)
            await contention(second, Counter({RATE_UNAVAILABLE: 8}), guarded)
            _docker("stop", "-t", "0", old)
            new_id = (await b.info("server"))["run_id"]
            assert new_id != old_id
            await asyncio.sleep(1.05)
            await burst(after, 1, RATE_UNAVAILABLE)
            await b.set(READY, new_id)
            await burst(after, 1, RATE_UNAVAILABLE)
            await b.zrem(FENCE, "incident")
            await contention(second, normal, guarded)
            await burst(after, 1)
            peer.drop = True
            key, status, code, *_ = await after(ws, conn)
            print("lost response", status, code)
            assert status == "UNKNOWN_OUTCOME"
            sent.append(key)
            check()
            await burst(after, LIMIT - 2)
            await burst(after, 1, RATE_LIMIT)

            await b.zadd(FENCE, {"restart": 0})
            _docker("restart", "-t", "0", new)
            restarted = _url(new)
            assert _docker("exec", new, "redis-cli", "ping") == "PONG"
            async with Redis.from_url(restarted) as fresh:
                assert not await fresh.exists(FENCE)
                write = client(restarted)
                current = (await fresh.info("server"))["run_id"]
                assert current != new_id
                print("restart before approval")
                await burst(write, 1, RATE_UNAVAILABLE if guarded else None)
                await fresh.set(READY, new_id)
                if guarded:
                    await burst(write, 1, RATE_UNAVAILABLE)
                    await contention(restarted, Counter({RATE_UNAVAILABLE: 8}), guarded)
                await fresh.zadd(FENCE, {"restart": 0})
                await burst(write, 1, RATE_UNAVAILABLE)
                await asyncio.sleep(1.05)
                await fresh.set(READY, current)
                await fresh.zrem(FENCE, "restart")
                await burst(write, LIMIT)
                await burst(write, 1, RATE_LIMIT)
        finally:
            await close_production_mcp_clients()
