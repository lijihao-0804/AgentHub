"""Opt in only with a newly started disposable Docker Redis on 127.0.0.1."""

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from packages.core.http.quota import (
    _RENEW,
    ModelLimits,
    QuotaError,
    RedisWorkspaceAdmission,
    RunLimits,
)
from tests.unit.test_model_gateway_service import context_for

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def client():
    port = os.environ.get("PLAT04_DISPOSABLE_REDIS_PORT")
    if not port:
        pytest.skip("Requires an isolated loopback Redis")
    async with Redis(host="127.0.0.1", port=int(port), socket_timeout=2) as redis:
        yield redis


async def test_shared_lease_renewal_and_rpm(client):
    a, b = context_for(uuid4()), context_for(uuid4())
    one, two = (RedisWorkspaceAdmission(client, RunLimits(1, 2), lease_ms=600) for _ in range(2))
    async with one.admit(a):
        await asyncio.sleep(0.85)
        with pytest.raises(QuotaError) as err:
            async with two.admit(a):
                pytest.fail()
        assert err.value.status_code == 429
        async with two.admit(b):
            pass
    async with two.admit(a):
        pass
    with pytest.raises(QuotaError) as err:
        async with one.admit(a):
            pytest.fail()
    assert err.value.code == "RATE_LIMITED"


@pytest.mark.parametrize(
    ("daily", "monthly", "tpm", "code"),
    [
        (5, 50, 100, "WORKSPACE_COST_LIMIT"),
        (50, 5, 100, "WORKSPACE_COST_LIMIT"),
        (50, 50, 5, "RATE_LIMITED"),
    ],
)
async def test_atomic_limits(client, daily, monthly, tpm, code):
    ctx = context_for(uuid4())
    admission = RedisWorkspaceAdmission(client, ModelLimits(20, 30, tpm, daily, monthly, "USD"))

    async def run():
        try:
            async with admission.admit(ctx, tokens=2, micros=2):
                return "ok"
        except QuotaError as exc:
            return exc.code

    result = await asyncio.gather(*(run() for _ in range(15)))
    assert result.count("ok") == 2 and result.count(code) == 13
    async with admission.admit(ctx, tokens=1, micros=1):
        pass
    async with admission.admit(context_for(uuid4()), tokens=2, micros=2):
        pass


async def test_expired_lease_cannot_renew_or_free_replacement(client):
    ctx = context_for(uuid4())
    key = "ah:q1:{" + ctx.workspace_id.replace("-", "") + "}:run:leases"
    await client.zadd(key, {"orphan": 1})
    assert await client.eval(_RENEW, 1, key, "orphan", 500) == 0
    admission = RedisWorkspaceAdmission(client, RunLimits(1, 10))
    async with admission.admit(ctx):
        assert await client.zrem(key, "orphan") == 0
        assert await client.zcard(key) == 1
    assert await client.zcard(key) == 0


async def test_api_worker_handoff_one_rpm_and_one_model_ceiling(client, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import UUID

    from apps.agent_run_composition import QuotaRunService
    from apps.api.app import create_app
    from apps.worker.runtime import _quota_scope, worker_quotas
    from packages.agent_runtime.runtime import AgentRunService
    from packages.core.config.settings import Settings
    from packages.model_gateway.gateway import ModelGatewayService
    from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
    from tests.unit.test_model_gateway_service import (
        FakeAdapter,
        FakeRepository,
        request,
        response,
        setup_chain,
    )
    from tests.unit.test_plat04_production import policy

    ctx, profiles, credential = setup_chain()
    row = policy(ctx, profiles[0], credential)
    settings = Settings(
        testing=True,
        workspace_quotas=[row],
        run_execution_in_worker=True,
        redis_url="redis://127.0.0.1:" + os.environ["PLAT04_DISPOSABLE_REDIS_PORT"] + "/0",
    )
    app = create_app(settings)
    run = SimpleNamespace(id=uuid4(), workspace_id=UUID(ctx.workspace_id))
    monkeypatch.setattr(AgentRunService, "_create_run", AsyncMock(return_value=run))
    adapter = FakeAdapter()
    adapter.complete_outcomes = {"primary": [response("primary")]}

    def gateway(session):
        return ModelGatewayService(FakeRepository(profiles, [credential]), adapter)

    prefix = "ah:q1:{" + run.workspace_id.hex + "}:"
    async with app.router.lifespan_context(app):
        api = QuotaRunService(
            object(), quotas=app.state.workspace_model_quota, model_gateway_factory=gateway
        )
        await api._create_run(ctx, profiles[0].id, "input")
        assert not await client.exists(prefix + "run:leases")
        assert not await client.exists(prefix + "model:rate")
        async with _quota_scope(settings):
            worker = QuotaRunService(
                object(), quotas=worker_quotas(settings), model_gateway_factory=gateway
            )

            async def invoke(state):
                assert await client.zcard(prefix + "run:leases") == 1
                with pytest.raises(QuotaError):
                    await api._create_run(ctx, profiles[0].id, "another")
                return await worker.model_gateway_factory(None).generate(
                    ctx, profiles[0].id, request()
                )

            graph = SimpleNamespace(context=ctx, invoke=invoke)
            assert await worker._invoke_graph(graph, {}, run) == response("primary")
            assert not await client.exists(prefix + "run:leases", prefix + "model:leases")
            with pytest.raises(QuotaError) as err:
                await worker._invoke_graph(graph, {}, run)
            assert err.value.code == "RATE_LIMITED"
        with pytest.raises(ModelAttemptBudgetError) as cap:
            await api.model_gateway_factory(None).generate(ctx, profiles[0].id, request())
        assert cap.value.code == "WORKSPACE_COST_LIMIT"
        assert adapter.complete_calls == ["primary"]
