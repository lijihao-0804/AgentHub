"""Production PLAT-04 composition with no external network or provider access."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from apps.agent_run_composition import QuotaRunService
from apps.api.app import create_app
from apps.worker import runtime
from apps.worker.tasks import agent_runs, evaluation
from packages.agent_runtime.runtime import AgentRunService
from packages.core.config.settings import Settings
from packages.core.http.quota import QuotaError
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.quota import WorkspaceQuotas
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from tests.unit.test_model_gateway_service import (
    FakeAdapter,
    FakeRepository,
    request,
    response,
    setup_chain,
)


def policy(ctx, profile, credential):
    return dict(
        organization_id=ctx.organization.organization_id,
        workspace_id=ctx.workspace_id,
        run_inflight=1,
        run_rpm=1,
        model_inflight=1,
        model_rpm=5,
        model_tpm=20000,
        currency="USD",
        daily_micros=100,
        monthly_micros=100,
        bounds=[
            dict(
                profile_id=str(profile.id),
                credential_id=str(credential.id),
                provider=credential.provider,
                model=profile.model,
                max_tokens=128,
                max_context_tokens=8192,
                temperature="0",
                timeout_seconds="10",
                operation="generate",
                tokens=8192,
                cost_micros=100,
                basis_identity="operator-price-v1",
            )
        ],
    )


def redis_stub():
    client = AsyncMock()
    client.time.return_value = (1700000000, 0)
    client.eval.return_value = 0
    client.__aenter__.return_value = client
    return client


def test_env_policy_is_opt_in_unique_and_strict(monkeypatch):
    ctx, profiles, credential = setup_chain()
    row = policy(ctx, profiles[0], credential)
    monkeypatch.setenv("AGENTHUB_WORKSPACE_QUOTAS", json.dumps([row]))
    assert Settings(testing=True).workspace_quotas[0].workspace_id == UUID(ctx.workspace_id)
    for bad in (
        [],
        [row, row],
        [dict(row, run_inflight=True)],
        [dict(row, bounds=row["bounds"] * 2)],
        [dict(row, unknown=2)],
    ):
        with pytest.raises(ValidationError):
            Settings(testing=True, workspace_quotas=bad)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        "model",
        "max_tokens",
        "max_context_tokens",
        "credential_id",
        "profile_id",
        "provider",
        "timeout_seconds",
        "temperature",
        "operation",
        "request_mode",
        None,
    ],
)
async def test_only_exact_profile_is_priced(field):
    ctx, profiles, credential = setup_chain()
    row = policy(ctx, profiles[0], credential)
    if field:
        row["bounds"][0][field] = dict(
            model="other",
            max_tokens=10,
            max_context_tokens=4000,
            credential_id=str(uuid4()),
            profile_id=str(uuid4()),
            provider="other",
            timeout_seconds="7",
            temperature="1",
            operation="stream",
            request_mode="non_thinking",
        )[field]
    redis = redis_stub()
    quotas = WorkspaceQuotas(redis, Settings(testing=True, workspace_quotas=[row]))
    adapter = FakeAdapter()
    adapter.complete_outcomes = {"primary": [response("primary")]}
    gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]), adapter, workspace_quota=quotas
    )
    call = gateway.generate(ctx, profiles[0].id, request())
    if field:
        with pytest.raises(ModelAttemptBudgetError) as exc:
            await call
        assert exc.value.code == "WORKSPACE_BOUND_UNAVAILABLE"
        redis.eval.assert_not_called()
        assert not adapter.complete_calls
    else:
        await call
        redis.eval.assert_awaited_once()
        assert redis.eval.await_args.args[10:13] == (8192, 20000, 100)


@pytest.mark.asyncio
async def test_api_lifespan_different_workspaces_and_shutdown(monkeypatch):
    a, profiles, credential = setup_chain()
    b, other, key = setup_chain()
    redis = redis_stub()
    monkeypatch.setattr(runtime.redis_asyncio, "from_url", lambda *args, **kwargs: redis)
    settings = Settings(
        testing=True,
        workspace_quotas=[
            policy(a, profiles[0], credential),
            dict(policy(b, other[0], key), run_inflight=3),
        ],
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        quotas = app.state.workspace_model_quota
        assert quotas is app.state.workspace_run_admission
        assert quotas.runs(a).limits.inflight == 1
        assert quotas.runs(b).limits.inflight == 3
        with pytest.raises(QuotaError):
            quotas.runs(a.model_copy(update={"organization": b.organization}))
        with pytest.raises(QuotaError):
            quotas.runs(a.model_copy(update={"workspace_id": str(uuid4())}))
        started = asyncio.Event()

        async def active():
            async with quotas.execution(a, uuid4()):
                started.set()
                await asyncio.Future()

        producer = asyncio.create_task(active())
        await asyncio.wait_for(started.wait(), 2)
    assert producer.cancelled()
    redis.zrem.assert_awaited_once()
    redis.aclose.assert_awaited_once()
    with pytest.raises(QuotaError):
        quotas.runs(a)


def test_worker_runtime_binds_and_closes_on_failure(monkeypatch):
    ctx, profiles, credential = setup_chain()
    settings = Settings(
        testing=True, workspace_quotas=[policy(ctx, profiles[0], credential)], redis_url="memory://"
    )
    redis = redis_stub()
    monkeypatch.setattr(runtime.redis_asyncio, "from_url", lambda *args, **kwargs: redis)
    worker = runtime.WorkerRuntime()
    monkeypatch.setattr(worker, "_ensure_database_async", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        "apps.agent_run_composition.production_retrieval_components",
        lambda settings: SimpleNamespace(
            dense=object(), sparse=object(), reranker=object(), index=object()
        ),
    )

    async def task(factory):
        quotas = runtime.worker_quotas(settings)
        service = agent_runs._build_service(settings, factory)
        assert isinstance(service, QuotaRunService)
        assert service.quotas is quotas
        assert service.model_gateway_factory(object()).workspace_quota is quotas
        assert (
            evaluation._production_model_gateway(
                object(), settings=settings, trace_sink=None
            ).workspace_quota
            is quotas
        )
        raise LookupError("task failed")

    try:
        with pytest.raises(LookupError, match="task failed"):
            worker.run(task, settings=settings)
        redis.__aexit__.assert_awaited_once()
        with pytest.raises(QuotaError):
            runtime.worker_quotas(settings)
    finally:
        worker.shutdown()


@pytest.mark.asyncio
async def test_producer_and_resume_independent_of_follower(monkeypatch):
    ctx, profiles, credential = setup_chain()
    redis = redis_stub()
    quotas = WorkspaceQuotas(
        redis, Settings(testing=True, workspace_quotas=[policy(ctx, profiles[0], credential)])
    )
    service = QuotaRunService(object(), quotas=quotas)
    run = SimpleNamespace(id=uuid4(), workspace_id=UUID(ctx.workspace_id))
    monkeypatch.setattr(AgentRunService, "_create_run", AsyncMock(return_value=run))
    monkeypatch.setattr(AgentRunService, "_invoke_graph", AsyncMock(return_value={}))
    monkeypatch.setattr(AgentRunService, "resume", AsyncMock(return_value=None))
    await service._create_run(ctx, uuid4(), "test")
    redis.set.assert_awaited_once()
    await service._invoke_graph(SimpleNamespace(context=ctx), {}, run)
    await service.resume(ctx, run_id=run.id, approval_id=uuid4())
    assert [call.args[-1] for call in redis.eval.await_args_list] == ["new", "claim", "resume"]
    assert redis.set.await_args.args[0] == redis.eval.await_args_list[1].args[5]
    assert redis.zrem.await_count == 3


@pytest.mark.asyncio
async def test_shutdown_drains_suspended_model_lease_once():
    ctx, profiles, credential = setup_chain()
    row = policy(ctx, profiles[0], credential)
    row["bounds"][0]["operation"] = "stream"
    redis = redis_stub()
    quotas = WorkspaceQuotas(redis, Settings(testing=True, workspace_quotas=[row]))
    adapter = FakeAdapter()
    adapter.stream_outcomes = {"primary": "success"}
    gateway = ModelGatewayService(
        FakeRepository(profiles, [credential]), adapter, workspace_quota=quotas
    )
    events = gateway.stream(ctx, profiles[0].id, request())
    await anext(events)
    await quotas.aclose()
    redis.zrem.assert_awaited_once()
    with pytest.raises(ModelAttemptBudgetError) as exc:
        await anext(events)
    assert exc.value.code == "UNKNOWN_OUTCOME"
    redis.zrem.assert_awaited_once()


@pytest.mark.asyncio
async def test_thread_replay_never_prepays_or_finishes_existing_run(monkeypatch):
    ctx, profiles, credential = setup_chain()
    redis = redis_stub()
    quotas = WorkspaceQuotas(
        redis, Settings(testing=True, workspace_quotas=[policy(ctx, profiles[0], credential)])
    )
    service = QuotaRunService(object(), quotas=quotas)
    existing = SimpleNamespace(id=uuid4(), status="SUCCEEDED")
    monkeypatch.setattr(AgentRunService, "_create_run", AsyncMock(return_value=existing))
    assert (
        await service._create_run(ctx, uuid4(), "input", thread_id=uuid4(), thread_turn_id=uuid4())
        is existing
    )
    redis.eval.assert_not_called()
    redis.set.assert_not_called()


@pytest.mark.asyncio
async def test_failed_prepaid_receipt_stops_new_run_before_dispatch(monkeypatch):
    ctx, profiles, credential = setup_chain()
    redis = redis_stub()
    redis.set.side_effect = ConnectionError
    quotas = WorkspaceQuotas(
        redis, Settings(testing=True, workspace_quotas=[policy(ctx, profiles[0], credential)])
    )
    service = QuotaRunService(object(), quotas=quotas)
    run = SimpleNamespace(id=uuid4())
    monkeypatch.setattr(AgentRunService, "_create_run", AsyncMock(return_value=run))
    complete = AsyncMock()
    monkeypatch.setattr(AgentRunService, "_complete_run", complete)
    with pytest.raises(QuotaError):
        await service._create_run(ctx, uuid4(), "input")
    assert complete.await_args.kwargs["failure_code"] == "WORKSPACE_QUOTA_UNAVAILABLE"
    redis.zrem.assert_awaited_once()
