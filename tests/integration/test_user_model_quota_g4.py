"""Opt-in synthetic admission races against a dedicated local Redis."""

import asyncio
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy.engine import make_url

from packages.core.http.quota import QuotaError
from packages.core.http.quota_policy import WorkspaceQuotaPolicy
from packages.model_gateway.quota import WorkspaceQuotas
from tests.unit.test_model_gateway_run_budget import context_for

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def redis():
    url = os.getenv("AGENTHUB_G4_TEST_REDIS_URL")
    if not url:
        pytest.skip("Requires dedicated local Redis")
    target = make_url(url)
    assert target.drivername == "redis" and target.host == "127.0.0.1" and not target.query
    async with Redis.from_url(url) as client:
        yield client


def actor(context, uid):
    org = context.organization
    principal = org.principal.model_copy(update={"user_id": uid, "request_id": uuid4().hex})
    return context.model_copy(
        update={"organization": org.model_copy(update={"principal": principal})}
    )


def policy(context, **kwargs):
    return WorkspaceQuotaPolicy(
        organization_id=UUID(context.organization.organization_id),
        workspace_id=UUID(context.workspace_id),
        run_inflight=1,
        run_rpm=1,
        model_inflight=20,
        model_rpm=20,
        model_tpm=1000,
        daily_micros=100,
        monthly_micros=100,
        currency="CNY",
        bounds=(),
        **kwargs,
    )


def quotas(redis, *policies):
    return WorkspaceQuotas(
        redis, SimpleNamespace(workspace_quotas=policies, workspace_quota_lease_ms=30000)
    )


async def admit(pool, ctx, cost=10):
    try:
        async with pool._entry(ctx)[2].admission.admit(ctx, tokens=2, micros=cost):
            return "ok"
    except QuotaError as exc:
        return exc.code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options,denial",
    [
        ({"model_user_rpm": 2}, "RATE_LIMITED"),
        ({"model_user_daily_micros": 20}, "WORKSPACE_COST_LIMIT"),
        ({"model_user_rpm": 3, "model_user_daily_micros": 20}, "WORKSPACE_COST_LIMIT"),
    ],
)
async def test_atomic_principal_limit_and_workspace_isolation(redis, options, denial):
    uid = str(uuid4())
    a, b = (actor(context_for(uuid4()), uid) for _ in range(2))
    pool = quotas(redis, policy(a, **options), policy(b, **options))
    try:
        results = await asyncio.gather(*(admit(pool, actor(a, uid)) for _ in range(8)))
        assert results.count("ok") == 2 and results.count(denial) == 6
        assert await admit(pool, b) == "ok"
        assert await admit(pool, actor(a, str(uuid4()))) == "ok"
        root = "ah:q1:{" + UUID(a.workspace_id).hex + "}:model:"
        assert await redis.zcard(root + "leases") == 0
        assert await admit(pool, actor(a, str(uuid4())), 71) == "WORKSPACE_COST_LIMIT"
        assert await admit(pool, actor(a, str(uuid4()))) == "ok"
        rates = await redis.hgetall(root + "rate")
        assert sum(int(v) for k, v in rates.items() if k.startswith(b"r")) == 4
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_workspace_refusal_never_charges_user_and_guard_key_stays_last(redis):
    ctx = actor(context_for(uuid4()), str(uuid4()))
    pool = quotas(redis, policy(ctx, model_user_rpm=1, model_user_daily_micros=100, guarded=True))
    root = "ah:q1:{" + UUID(ctx.workspace_id).hex + "}:"
    try:
        assert await admit(pool, ctx) == "WORKSPACE_QUOTA_UNAVAILABLE"
        info = await redis.info("server")
        await redis.set(root + "ready", info["run_id"], ex=60)
        assert await admit(pool, actor(ctx, str(uuid4())), 80) == "ok"
        assert await admit(pool, ctx, 21) == "WORKSPACE_COST_LIMIT"
        assert await admit(pool, ctx, 20) == "ok"
        assert await admit(pool, ctx) == "RATE_LIMITED"
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_identity_required_only_for_opted_in_model(redis):
    ctx = context_for(uuid4())
    old = quotas(redis, policy(ctx))
    new = quotas(redis, policy(ctx, model_user_rpm=1))
    try:
        assert await admit(old, ctx) == "ok"
        for uid in (None, "", str(UUID(int=0)), "arbitrary:subject"):
            assert await admit(new, actor(ctx, uid)) == "WORKSPACE_SCOPE_INVALID"
        async with new.runs(ctx).admit(ctx):
            pass
        assert await admit(new, actor(ctx, str(uuid4()))) == "ok"
    finally:
        await old.aclose()
        await new.aclose()


@pytest.mark.parametrize("name", ["model_user_rpm", "model_user_daily_micros"])
@pytest.mark.parametrize("value", [True, 0, -1, 2**52, "2"])
def test_user_limits_strict(name, value):
    with pytest.raises(ValueError):
        policy(context_for(uuid4()), **{name: value})
