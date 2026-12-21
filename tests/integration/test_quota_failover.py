"""Local-only PLAT-04 replication loss with synthetic gateway dispatches."""

import asyncio
import os
from collections import Counter
from contextlib import AsyncExitStack
from time import perf_counter
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis

from packages.core.http.quota import QuotaError
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.quota import WorkspaceQuotas
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from tests.integration.test_mcp_failover import _url, cut_replication
from tests.integration.test_mcp_failover import pair as pair
from tests.integration.test_mcp_process_load import _docker
from tests.support.settings import declared_settings
from tests.unit.test_model_gateway_service import (
    FakeAdapter,
    FakeRepository,
    request,
    response,
    setup_chain,
)
from tests.unit.test_plat04_production import policy

UNAVAILABLE = "WORKSPACE_QUOTA_UNAVAILABLE"


class Traffic:
    def __init__(self, guarded):
        self.ctx, self.profiles, self.credential = setup_chain()
        row = policy(self.ctx, self.profiles[0], self.credential)
        row.update(
            run_inflight=8,
            run_rpm=4,
            model_inflight=8,
            model_rpm=32,
            model_tpm=8192 * 32,
            daily_micros=400,
            monthly_micros=400,
        )
        if guarded:
            row["guarded"] = True
        self.settings = declared_settings(
            workspace_quotas=[row],
            workspace_quota_lease_ms=1200,
        )
        assert self.settings.workspace_quotas[0].guarded is guarded
        self.prefix = "ah:q1:{" + UUID(self.ctx.workspace_id).hex + "}:"
        self.ready = self.prefix + "ready"
        self.adapter = FakeAdapter()
        self.adapter.complete_outcomes = {"primary": [response("primary")] * 32}

    async def burst(self, url, grants, *, closed=False):
        async def one(client, model):
            quotas = WorkspaceQuotas(client, self.settings)
            try:
                if model:
                    gateway = ModelGatewayService(
                        FakeRepository(self.profiles, [self.credential]),
                        self.adapter,
                        workspace_quota=quotas,
                    )
                    await gateway.generate(self.ctx, self.profiles[0].id, request())
                else:
                    async with quotas.runs(self.ctx).admit(self.ctx):
                        pass
                return "ok"
            except (QuotaError, ModelAttemptBudgetError) as exc:
                return exc.code
            finally:
                await quotas.aclose()

        async with AsyncExitStack() as stack:
            clients = [
                await stack.enter_async_context(Redis.from_url(url, socket_timeout=1))
                for _ in range(8)
            ]
            for model, denial in ((False, "RATE_LIMITED"), (True, "WORKSPACE_COST_LIMIT")):
                start = perf_counter()
                result = Counter(await asyncio.gather(*(one(c, model) for c in clients)))
                print(
                    "guarded",
                    self.settings.workspace_quotas[0].guarded,
                    "model" if model else "run",
                    result,
                    round(1000 * (perf_counter() - start), 2),
                    "ms",
                    "dispatches",
                    len(self.adapter.complete_calls),
                )
                assert result == Counter(
                    {"ok": grants, UNAVAILABLE if closed else denial: 8 - grants}
                )


@pytest.mark.skipif(os.getenv("AGENTHUB_RUN_QUOTA_FAILOVER") != "1", reason="local Docker opt-in")
@pytest.mark.asyncio
async def test_quota_failover(pair):
    link, name, old, new = pair
    first, second = _url(old), _url(new)
    plain, guarded = Traffic(False), Traffic(True)
    async with asyncio.timeout(60), Redis.from_url(first) as a, Redis.from_url(second) as b:
        await b.execute_command("REPLICAOF", name, 6379)
        old_id = (await a.info("server"))["run_id"]
        await a.set(guarded.ready, old_id)
        async with asyncio.timeout(20):
            while await b.get(guarded.ready) != old_id.encode():
                await asyncio.sleep(0.05)
        await cut_replication(link, old, b)
        start = perf_counter()
        for traffic in (plain, guarded):
            await traffic.burst(first, 4)
            assert not await b.exists(traffic.prefix + "model:rate", traffic.prefix + "run:rate")
        await b.execute_command("REPLICAOF", "NO", "ONE")
        assert await b.get(guarded.ready) == old_id.encode()
        await plain.burst(second, 4)
        await guarded.burst(second, 0, closed=True)
        assert perf_counter() - start < 60
        assert len(plain.adapter.complete_calls) == 8
        assert len(guarded.adapter.complete_calls) == 4

        # Drain and copy only the synthetic counters, never the old approval.
        await a.delete(guarded.ready)
        history = {}
        async for key in a.scan_iter(match=guarded.prefix + "*"):
            history[key] = await a.hgetall(key)
        assert len(history) == 3
        _docker("stop", "-t", "0", old)
        new_id = (await b.info("server"))["run_id"]
        for key, fields in history.items():
            await b.hset(key, mapping=fields)
        await b.set(guarded.ready, new_id)
        await guarded.burst(second, 0)
        await check_revocation(guarded, b)
        _docker("restart", "-t", "0", new)
        assert _docker("exec", new, "redis-cli", "ping") == "PONG"
        restarted = _url(new)
        await plain.burst(restarted, 4)
        await guarded.burst(restarted, 0, closed=True)
        assert len(plain.adapter.complete_calls) == 12
        assert len(guarded.adapter.complete_calls) == 4


async def check_revocation(traffic, db):
    quotas = WorkspaceQuotas(db, traffic.settings)
    run = quotas.runs(traffic.ctx)
    try:
        paid = uuid4()
        await run.prepay(traffic.ctx, paid)
        async with run.admit(traffic.ctx, run_id=paid):
            pass
        with pytest.raises(QuotaError) as reused:
            async with run.admit(traffic.ctx, run_id=paid):
                pytest.fail("prepayment reused")
        assert reused.value.code == "RATE_LIMITED"

        async def hold():
            async with run.admit(traffic.ctx, resume=True):
                await db.delete(traffic.ready)
                await asyncio.sleep(3)
                pytest.fail("renewal survived revocation")

        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(hold())
        for options in ({"resume": True}, {"run_id": uuid4()}):
            with pytest.raises(QuotaError) as err:
                async with run.admit(traffic.ctx, **options):
                    pytest.fail("unguarded handoff")
            assert err.value.code == UNAVAILABLE
        with pytest.raises(QuotaError):
            await run.prepay(traffic.ctx, uuid4())
    finally:
        await quotas.aclose()
