"""Opt-in, local PostgreSQL + Redis. No provider or live tenant is used."""

import asyncio
import json
import os
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy import insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from packages.control_plane.models import (
    AuditLog,
    Organization,
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.services import TenantService
from packages.core.database import Base
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import PrincipalContext
from packages.core.http.quota_policy import WorkspaceQuotaPolicy
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter
from packages.model_gateway.egress import ProviderEgressPolicy
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.pilot_budget_models import SupportPilotBudget
from packages.model_gateway.quota import WorkspaceQuotas
from packages.model_gateway.registry import ProviderRegistry
from packages.model_gateway.repositories import SqlAlchemyModelGatewayRepository
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError, ModelAttemptKind
from tests.support.ae6b_database_urls import async_test_database_url
from tests.unit.test_model_gateway_run_budget import RecordingAttemptBudget, request
from tests.unit.test_model_gateway_service import RecordingTraceSink

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def stores():
    redis_url = os.getenv("AGENTHUB_G4_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Requires dedicated local Redis and AGENTHUB_TEST_DATABASE_URL")
    url = async_test_database_url(os.getenv("AGENTHUB_TEST_DATABASE_URL"))
    target = make_url(redis_url)
    assert url.host == target.host == "127.0.0.1"
    assert target.drivername == "redis" and not target.query
    assert set(url.query) <= {"ssl"}
    engine = create_async_engine(url, hide_parameters=True)
    try:
        async with engine.connect() as connection, Redis.from_url(redis_url) as redis:
            # All DDL and synthetic identities roll back, including denial audit commits.
            transaction = await connection.begin()
            schema = "g4_" + uuid4().hex
            await connection.execute(text(f"CREATE SCHEMA {schema}"))
            await connection.execute(text(f"SET LOCAL search_path TO {schema}"))
            tables = [
                User,
                Organization,
                OrganizationMembership,
                Workspace,
                WorkspaceMembership,
                AuditLog,
                ProviderCredential,
                ModelProfile,
                SupportPilotBudget,
            ]
            await connection.run_sync(
                Base.metadata.create_all, tables=[t.__table__ for t in tables]
            )
            async with AsyncSession(
                connection, join_transaction_mode="create_savepoint", expire_on_commit=False
            ) as db:
                yield db, redis
            await transaction.rollback()
    finally:
        await engine.dispose()


async def tenant(db):
    org, ws, cred, primary, fallback = (uuid4() for _ in range(5))
    users = [uuid4() for _ in range(3)]
    for uid in users:
        email = uid.hex + "@example.invalid"
        await db.execute(
            insert(User).values(
                id=uid, email=email, normalized_email=email, password_hash="synthetic"
            )
        )
    await db.execute(insert(Organization).values(id=org, created_by=users[0], name="unit"))
    await db.execute(insert(Workspace).values(id=ws, organization_id=org, name="unit"))
    for uid in users:
        await db.execute(
            insert(OrganizationMembership).values(organization_id=org, user_id=uid, role="MEMBER")
        )
        if uid != users[-1]:
            await db.execute(
                insert(WorkspaceMembership).values(
                    organization_id=org, workspace_id=ws, user_id=uid, role="DEVELOPER"
                )
            )
    await db.execute(
        insert(ProviderCredential).values(
            id=cred,
            workspace_id=ws,
            provider="deepseek",
            name="unit",
            secret_ciphertext="synthetic",
        )
    )
    bounds = []
    for pid in (fallback, primary):
        profile = dict(model="deepseek-flash", max_tokens=128, temperature=0, timeout_seconds=10)
        await db.execute(
            insert(ModelProfile).values(
                **profile,
                id=pid,
                workspace_id=ws,
                provider_credential_id=cred,
                fallback_profile_id=fallback if pid == primary else None,
                capabilities=dict(
                    streaming=True,
                    max_context_tokens=8192,
                    gateway_adapter="native",
                    reasoning_mode="auto",
                    reasoning_modes=["off", "low", "high"],
                ),
            )
        )
        for operation in ("generate", "stream"):
            bounds.append(
                dict(
                    **profile,
                    profile_id=pid,
                    credential_id=cred,
                    provider="deepseek",
                    max_context_tokens=8192,
                    operation=operation,
                    tokens=8192,
                    cost_micros=10,
                    basis_identity="synthetic",
                )
            )
    policy = WorkspaceQuotaPolicy(
        organization_id=org,
        workspace_id=ws,
        run_rpm=10,
        run_inflight=1,
        model_inflight=1,
        model_rpm=10,
        model_tpm=81920,
        currency="CNY",
        daily_micros=20,
        monthly_micros=20,
        bounds=tuple(bounds),
    )
    principals = [
        PrincipalContext(request_id=uuid4().hex, trace_id=uuid4().hex, user_id=str(u))
        for u in users
    ]
    service = TenantService()
    contexts = [
        (await service.get_workspace_access(db, principal=p, workspace_id=ws)).context
        for p in principals[:2]
    ]
    return SimpleNamespace(
        ws=ws,
        primary=primary,
        cred=cred,
        policy=policy,
        first=contexts[0],
        second=contexts[1],
        outsider=principals[2],
    )


@pytest_asyncio.fixture
async def lab(stores):
    db, redis = stores
    a, b = await tenant(db), await tenant(db)
    quotas = WorkspaceQuotas(
        redis,
        SimpleNamespace(workspace_quotas=(a.policy, b.policy), workspace_quota_lease_ms=30000),
    )
    budget = RecordingAttemptBudget([])
    trace = RecordingTraceSink()
    attempts = []
    replies = []

    async def dispatch(req):
        attempts.append(json.loads(req.content)["model"])
        outcome = replies.pop(0)
        if isinstance(outcome, asyncio.Event):
            outcome.set()
            await asyncio.Future()
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, httpx.Response):
            return outcome
        return httpx.Response(
            outcome,
            json={
                "choices": [{"message": {"content": "synthetic-output"}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                    "prompt_cache_hit_tokens": 0,
                },
            },
        )

    registry = ProviderRegistry()
    registry._instances["native"] = NativeProviderAdapter(
        egress_policy=ProviderEgressPolicy(),
        egress_transport_factory=lambda *_: httpx.MockTransport(dispatch),
    )
    repo = SqlAlchemyModelGatewayRepository(
        db, credential_cipher=SimpleNamespace(decrypt=lambda _: "synthetic-provider-token")
    )
    gateway = ModelGatewayService(
        repo, registry, workspace_quota=quotas, attempt_budget=budget, trace_sink=trace
    )
    try:
        yield SimpleNamespace(
            db=db,
            redis=redis,
            a=a,
            b=b,
            quota=quotas,
            budget=budget,
            gateway=gateway,
            attempts=attempts,
            replies=replies,
            trace=trace,
        )
    finally:
        await quotas.aclose()


async def charges(lab, tenant):
    root = "ah:q1:{" + tenant.ws.hex + "}:model:"
    assert await lab.redis.zcard(root + "leases") == 0
    seconds, _ = await lab.redis.time()
    month = datetime.fromtimestamp(seconds, UTC).strftime("%Y%m")
    values = await lab.redis.hgetall(root + "cost:" + month)
    if not values:
        return 0
    assert values.pop(b"currency") == b"CNY"
    day = int(values[f"d{seconds // 86400}".encode()])
    assert day == int(values[f"m{month}".encode()])
    return day


async def test_membership_audit_cross_scope_and_credential_revocation(lab):
    a, b = lab.a, lab.b
    with pytest.raises(AgentHubError) as denied:
        await TenantService().get_workspace_access(lab.db, principal=a.outsider, workspace_id=a.ws)
    assert denied.value.status_code == 404
    audit = (await lab.db.scalars(select(AuditLog))).one()
    assert audit.action == "authorization_denied" and audit.workspace_id == a.ws
    assert str(audit.actor_user_id) == a.outsider.user_id
    assert await lab.gateway.repository.get_provider_credential(b.first, a.cred) is None
    with pytest.raises(ModelGatewayError) as error:
        await lab.gateway.generate(b.first, a.primary, request())
    assert error.value.code == ModelGatewayErrorCode.MODEL_PROFILE_DISABLED
    wrong_org = a.first.model_copy(update={"organization": b.first.organization})
    with pytest.raises(ModelAttemptBudgetError) as wrong:
        await lab.gateway.generate(wrong_org, a.primary, request())
    assert wrong.value.code == "WORKSPACE_SCOPE_INVALID"
    credential = await lab.db.get(ProviderCredential, a.cred)
    credential.enabled = False
    await lab.db.flush()
    with pytest.raises(ModelGatewayError) as revoked:
        await lab.gateway.generate(a.first, a.primary, request())
    assert revoked.value.code == ModelGatewayErrorCode.MODEL_PROFILE_DISABLED
    assert not lab.budget.reservations and not lab.attempts
    assert await charges(lab, a) == await charges(lab, b) == 0


async def test_two_users_compete_cancel_releases_slot_not_cost(lab):
    a, b = lab.a, lab.b
    entered = asyncio.Event()
    lab.replies.extend([entered, 200, 200])
    generate = lab.gateway.generate
    task = asyncio.create_task(generate(a.first, a.primary, request()))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        with pytest.raises(ModelAttemptBudgetError) as denied:
            await generate(a.second, a.primary, request())
        assert denied.value.code == "RATE_LIMITED"
        assert len(lab.budget.reservations) == len(lab.attempts) == 1
        await generate(b.first, b.primary, request())
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert lab.budget.unknown == lab.budget.reservations[:1]
    assert await charges(lab, a) == await charges(lab, b) == 10
    await generate(a.second, a.primary, request())
    with pytest.raises(ModelAttemptBudgetError) as capped:
        await generate(a.first, a.primary, request())
    assert capped.value.code == "WORKSPACE_COST_LIMIT"
    assert await charges(lab, a) == 20
    assert len(lab.attempts) == len(lab.budget.reservations) == 3


@pytest.mark.parametrize("stream", [False, True])
async def test_ambiguous_attempt_is_not_replayed(lab, stream):
    a = lab.a
    lab.replies.extend([httpx.ReadTimeout("synthetic"), 200])
    with pytest.raises(ModelAttemptBudgetError) as unknown:
        if stream:
            await anext(lab.gateway.stream(a.first, a.primary, request(retry_attempts=2)))
        else:
            await lab.gateway.generate(a.first, a.primary, request(retry_attempts=2))
    assert unknown.value.code == "UNKNOWN_OUTCOME"
    assert len(lab.attempts) == len(lab.budget.unknown) == len(lab.budget.reservations) == 1
    assert await charges(lab, a) == 10


@pytest.mark.parametrize("close", [False, True])
async def test_visible_stream_does_not_fallback(lab, close):
    a = lab.a
    partial = b'data: {"choices":[{"delta":{"content":"visible"}}]}\n\n'
    lab.replies.extend([httpx.Response(200, content=partial), 200])
    events = lab.gateway.stream(a.first, a.primary, request(retry_attempts=2))
    assert (await anext(events)).message_delta == "visible"
    if close:
        await events.aclose()
    else:
        with pytest.raises(ModelAttemptBudgetError) as exc:
            await anext(events)
        assert exc.value.code == "UNKNOWN_OUTCOME"
    assert len(lab.attempts) == len(lab.budget.unknown) == 1
    assert await charges(lab, a) == 10


async def test_explicit_refusal_pre_visible_fallback_is_separately_charged(lab):
    a = lab.a
    lab.replies.extend([429, 200])
    result = await lab.gateway.generate(a.first, a.primary, request())
    assert result.content == "synthetic-output"
    assert len(lab.attempts) == len(lab.budget.reservations) == 2
    assert [r.attempt_kind for r in lab.budget.reservations] == [
        ModelAttemptKind.MAIN_MODEL,
        ModelAttemptKind.FALLBACK,
    ]
    assert await charges(lab, a) == 20
    attributes = lab.trace.spans[-1].end_calls[-1]["attributes"]
    assert attributes["attempt_count"] == 2 and attributes["fallback_used"] is True
    assert attributes["gateway_adapter"] == "native" and attributes["reasoning_mode"] == "off"
    assert "estimated_cost" not in attributes
    assert attributes["last_attempt_estimated_cost"] == result.cost_estimate.amount
    traces = repr([s.end_calls for s in lab.trace.spans])
    assert "synthetic-provider-token" not in traces and "synthetic-output" not in traces


async def test_fallback_requires_own_valid_bound_before_dispatch(lab):
    a = lab.a
    primary = await lab.db.get(ModelProfile, a.primary)
    fallback = await lab.db.get(ModelProfile, primary.fallback_profile_id)
    fallback.max_tokens += 1
    await lab.db.flush()
    lab.replies.extend([429, 200])
    with pytest.raises(ModelAttemptBudgetError) as denied:
        await lab.gateway.generate(a.first, a.primary, request())
    assert denied.value.code == "WORKSPACE_BOUND_UNAVAILABLE"
    assert len(lab.attempts) == len(lab.budget.reservations) == 1
    assert await charges(lab, a) == 10


async def test_redis_lease_revocation_on_suspended_stream(lab):
    a = lab.a
    wire = b'data: {"choices":[{"delta":{"content":"visible"}}]}\n\ndata: [DONE]\n\n'
    lab.replies.extend([httpx.Response(200, content=wire), 200])
    events = lab.gateway.stream(a.first, a.primary, request())
    assert (await anext(events)).message_delta == "visible"
    await lab.quota.aclose()
    with pytest.raises(ModelAttemptBudgetError) as exc:
        await anext(events)
    assert exc.value.code == "UNKNOWN_OUTCOME"
    assert len(lab.attempts) == len(lab.budget.unknown) == 1
    assert await charges(lab, a) == 10
