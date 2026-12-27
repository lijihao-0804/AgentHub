import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from apps.api.knowledge_dependencies import admit_workspace_run
from packages.core.http.quota import ModelLimits, QuotaError, RedisWorkspaceAdmission, RunLimits
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.quota import DispatchBound, WorkspaceModelQuota
from packages.model_gateway.run_budget_adapter import AttemptCostUpperBound, ModelAttemptBudgetError
from tests.unit.test_model_gateway_service import (
    FakeAdapter,
    FakeRepository,
    request,
    response,
    setup_chain,
)

pytestmark = pytest.mark.asyncio


def configured():
    ctx, profiles, credential = setup_chain()
    redis = AsyncMock()
    redis.time.return_value = (1700000000, 0)
    redis.eval.return_value = 0
    source = AsyncMock(
        return_value=DispatchBound(
            250, AttemptCostUpperBound(Decimal("0.0000011"), "USD", "price-v1")
        )
    )
    admission = RedisWorkspaceAdmission(redis, ModelLimits(1, 5, 2000, 100, 500, "USD"))
    gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]),
        FakeAdapter(),
        workspace_quota=WorkspaceModelQuota(admission, source),
    )
    return gateway, ctx, profiles[0].id, redis, source


@pytest.mark.parametrize(
    "bad",
    [
        None,
        DispatchBound(1, AttemptCostUpperBound(Decimal(1), "USD", "p")),
        DispatchBound(200, AttemptCostUpperBound(Decimal(1), "EUR", "p")),
    ],
)
async def test_no_dispatch_without_bound(bad):
    gateway, ctx, pid, redis, source = configured()
    source.return_value = bad
    with pytest.raises(ModelAttemptBudgetError) as e:
        await gateway.generate(ctx, pid, request())
    assert e.value.code == "WORKSPACE_BOUND_UNAVAILABLE"
    redis.eval.assert_not_called()
    assert not gateway.adapter.complete_calls


async def test_profile_health_requires_paid_primary_and_obeys_open_circuit():
    gateway, ctx, pid, redis, source = configured()
    gateway.adapter.health = AsyncMock()
    redis.eval.return_value = 3
    result = await gateway.health(ctx, pid)
    assert result.failure_code == "WORKSPACE_COST_LIMIT"
    gateway.adapter.health.assert_not_called()
    assert not gateway.adapter.complete_calls
    assert source.await_args.args[-1] == "generate"

    redis.eval.return_value = 0
    gateway.adapter.complete_outcomes = {"primary": [response("ok")]}
    assert (await gateway.health(ctx, pid)).status.value == "healthy"
    for _ in range(3):
        gateway.circuit_breaker.record_failure("deepseek", "primary")
    assert (await gateway.health(ctx, pid)).status.value == "unavailable"
    assert redis.eval.await_count == 2
    assert gateway.adapter.complete_calls == ["primary"]


async def test_retry_charged_before_send_and_fallback_blocked():
    gateway, ctx, pid, redis, source = configured()
    gateway.adapter.complete_outcomes = {
        "primary": [ModelGatewayError(ModelGatewayErrorCode.MODEL_RATE_LIMITED, retryable=True)]
    }
    redis.eval.side_effect = [0, 3]
    with pytest.raises(ModelAttemptBudgetError) as e:
        await gateway.generate(ctx, pid, request())
    assert e.value.code == "WORKSPACE_COST_LIMIT"
    assert [call.args[1].model for call in source.await_args_list] == ["primary", "fallback"]
    assert gateway.adapter.complete_calls == ["primary"]
    assert redis.eval.await_args.args[10:13] == (250, 2000, 2)
    redis.zrem.assert_awaited_once()


@pytest.mark.parametrize("stream", [True, False])
async def test_unknown_never_replayed(stream):
    gateway, ctx, pid, redis, _ = configured()
    gateway.adapter.complete = AsyncMock(side_effect=TimeoutError)
    gateway.adapter.stream_outcomes = {"primary": "pre-visible-error"}
    with pytest.raises(ModelAttemptBudgetError) as e:
        if stream:
            await anext(gateway.stream(ctx, pid, request(retry_attempts=2)))
        else:
            await gateway.generate(ctx, pid, request(retry_attempts=2))
    assert e.value.code == "UNKNOWN_OUTCOME"
    redis.eval.assert_awaited_once()
    redis.zrem.assert_awaited_once()


async def test_stream_close_releases_only_lease():
    gateway, ctx, pid, redis, _ = configured()
    gateway.adapter.stream_outcomes = {"primary": "success"}
    events = gateway.stream(ctx, pid, request())
    await anext(events)
    redis.zrem.assert_not_called()
    await events.aclose()
    redis.zrem.assert_awaited_once_with(
        redis.eval.await_args.args[2], redis.eval.await_args.args[6]
    )


async def test_cancel_during_acquire():
    gateway, ctx, pid, redis, _ = configured()
    started = asyncio.Event()

    async def wait(*args):
        started.set()
        await asyncio.Future()

    redis.eval.side_effect = wait
    task = asyncio.create_task(gateway.generate(ctx, pid, request()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    redis.zrem.assert_awaited_once()
    assert not gateway.adapter.complete_calls


async def test_lost_lease_cancels_dispatch():
    gateway, ctx, pid, redis, _ = configured()
    gateway.workspace_quota.admission.lease_ms = 300
    gateway.adapter.complete_delays = {"primary": 5}
    redis.eval.side_effect = [0, 0]
    with pytest.raises(ModelAttemptBudgetError) as exc:
        await asyncio.wait_for(gateway.generate(ctx, pid, request()), 2)
    assert exc.value.code == "UNKNOWN_OUTCOME"
    assert gateway.adapter.complete_calls == ["primary"]
    redis.zrem.assert_awaited_once()


async def test_scope_and_redis_failure_closed():
    gateway, ctx, pid, redis, _ = configured()
    bad = ctx.model_copy(
        update={"organization": ctx.organization.model_copy(update={"organization_id": "?"})}
    )
    with pytest.raises(ModelAttemptBudgetError) as err:
        await gateway.generate(bad, pid, request())
    assert err.value.code == "WORKSPACE_SCOPE_INVALID"
    redis.eval.assert_not_called()
    redis.eval.side_effect = ConnectionError("secret")
    with pytest.raises(ModelAttemptBudgetError) as err:
        await gateway.generate(ctx, pid, request())
    assert err.value.code == "WORKSPACE_QUOTA_UNAVAILABLE"
    assert not gateway.adapter.complete_calls


async def test_request_scope():
    _, ctx, _, redis, _ = configured()
    state = SimpleNamespace(workspace_run_admission=RedisWorkspaceAdmission(redis, RunLimits(1, 2)))
    req = SimpleNamespace(app=SimpleNamespace(state=state))
    ctx = ctx.model_copy(update={"permissions": frozenset({"agent_run"})})
    with pytest.raises(QuotaError):
        await anext(admit_workspace_run(req, uuid4(), ctx))
    redis.eval.assert_not_called()
    dep = admit_workspace_run(req, UUID(ctx.workspace_id), ctx)
    assert await anext(dep) == ctx
    redis.zrem.assert_not_called()
    await dep.aclose()
    redis.zrem.assert_awaited_once()


async def test_success():
    gateway, ctx, pid, redis, _ = configured()
    gateway.adapter.complete_outcomes = {"primary": [response("primary")]}
    assert await gateway.generate(ctx, pid, request()) == response("primary")
    redis.zrem.assert_awaited_once()


async def test_run_service_factory_is_idempotent_and_does_not_mutate_gateway():
    from apps.api.agent_runtime_dependencies import get_production_agent_run_service

    gateway, ctx, pid, redis, _ = configured()
    quota = gateway.workspace_quota
    gateway.workspace_quota = None
    service = SimpleNamespace(model_gateway_factory=lambda session: gateway)
    state = SimpleNamespace(
        db_session_factory=object(), agent_run_service=service, workspace_model_quota=quota
    )
    req = SimpleNamespace(app=SimpleNamespace(state=state))
    first = get_production_agent_run_service(req).model_gateway_factory
    assert get_production_agent_run_service(req).model_gateway_factory is first
    redis.eval.return_value = 3
    with pytest.raises(ModelAttemptBudgetError):
        await first(None).generate(ctx, pid, request())
    assert gateway.workspace_quota is None
    assert not gateway.adapter.complete_calls


async def test_cancel_after_dispatch_preserves_run_hold():
    gateway, ctx, pid, redis, _ = configured()
    started = asyncio.Event()

    async def blocked(*args):
        started.set()
        await asyncio.Future()

    gateway.adapter.complete = blocked
    budget = AsyncMock()
    gateway.attempt_budget = budget
    task = asyncio.create_task(gateway.generate(ctx, pid, request()))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    budget.mark_unknown_outcome.assert_awaited_once_with(budget.reserve_attempt.return_value)
    redis.zrem.assert_awaited_once()


async def test_quota_denial_precedes_run_reservation():
    gateway, ctx, pid, redis, _ = configured()
    gateway.attempt_budget = AsyncMock()
    redis.eval.return_value = 2
    with pytest.raises(ModelAttemptBudgetError) as exc:
        await gateway.generate(ctx, pid, request())
    assert exc.value.code == "RATE_LIMITED"
    gateway.attempt_budget.reserve_attempt.assert_not_called()
    assert not gateway.adapter.complete_calls


async def test_interrupted_visible_stream_does_not_fallback():
    gateway, ctx, pid, redis, _ = configured()
    gateway.adapter.stream_outcomes = {"primary": "message-interrupted"}
    events = gateway.stream(ctx, pid, request())
    await anext(events)
    with pytest.raises(ModelAttemptBudgetError) as exc:
        await anext(events)
    assert exc.value.code == "UNKNOWN_OUTCOME"
    assert gateway.adapter.stream_calls == ["primary"]
    redis.zrem.assert_awaited_once()


async def test_suspended_stream_never_cancels_consumer_or_restarts_after_lease_loss():
    gateway, ctx, pid, redis, _ = configured()
    gateway.workspace_quota.admission.lease_ms = 300
    lost = asyncio.Event()

    async def eval_redis(script, n, *args):
        if n == 1:
            lost.set()
        return 0

    redis.eval.side_effect = eval_redis
    gateway.adapter.stream_outcomes = {"primary": "success"}
    events = gateway.stream(ctx, pid, request())
    await anext(events)
    await asyncio.wait_for(lost.wait(), 2)
    with pytest.raises(ModelAttemptBudgetError) as err:
        await anext(events)
    assert err.value.code == "UNKNOWN_OUTCOME"
    assert gateway.adapter.stream_calls == ["primary"]
    redis.zrem.assert_awaited_once()


async def test_cross_tenant_credential_rejected():
    gateway, ctx, pid, redis, _ = configured()
    credential = next(iter(gateway.repository.credentials.values()))
    credential.workspace_id = uuid4()
    gateway.repository.get_provider_credential = AsyncMock(return_value=credential)
    with pytest.raises(ModelAttemptBudgetError) as err:
        await gateway.generate(ctx, pid, request())
    assert err.value.code == "WORKSPACE_SCOPE_INVALID"
    redis.eval.assert_not_called()
    assert not gateway.adapter.complete_calls
