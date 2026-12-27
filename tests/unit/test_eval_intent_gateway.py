"""Exercise the real planner, detached gateway, policy and receipt parser, all in memory."""

import json
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from apps.api import evaluation_assistant as planner
from apps.api.error_handlers import install_error_handlers
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.evaluation.intent import MODEL_INSTRUCTION
from packages.model_gateway.adapters.openai_compatible.response import parse_response
from packages.model_gateway.contracts import AliyunDeepSeekRequestMode, ModelResponse
from packages.model_gateway.gateway import ModelGatewayService, SessionScopedModelGenerator
from packages.model_gateway.provider_policy import resolve_options, sampling_options
from packages.model_gateway.registry import ProviderRegistry
from packages.model_gateway.repositories import SqlAlchemyModelGatewayRepository
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.model_gateway.timing import mark_dispatch

pytestmark = pytest.mark.asyncio
_METER = {"input_tokens": 100, "output_tokens": 10, "amount": "0.00003", "currency": "CNY"}


@pytest_asyncio.fixture
async def gateway(monkeypatch):
    ws = uuid4()
    context = SimpleNamespace(
        workspace_id=str(ws),
        user_id=str(uuid4()),
        permissions={"workspace_read", "evaluation_manage", "agent_run"},
        request_id="synthetic",
        organization=SimpleNamespace(principal=SimpleNamespace(trace_id="synthetic")),
    )
    profile = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws,
        provider_credential_id=uuid4(),
        model="qwen-flash",
        temperature=Decimal("1"),
        max_tokens=256,
        timeout_seconds=Decimal("20"),
        enabled=True,
        fallback_profile_id=None,
        capabilities={"max_context_tokens": 8192, "gateway_adapter": "native"},
    )
    route = SimpleNamespace(
        id=profile.provider_credential_id,
        workspace_id=ws,
        enabled=True,
        provider="openai-compatible",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    state = SimpleNamespace(
        profile=profile, route=route, context=context, sends=[], checks=0, mode="ok", sessions=0
    )

    async def authorize(request: Request):
        async def check():
            state.checks += 1
            if state.mode == "drift":
                profile.max_tokens = 24
            if state.mode == "disabled":
                profile.enabled = False
            if state.mode == "expired" and state.sends:
                raise AgentHubError("SESSION_REQUIRED", "expired", 401)
            if state.mode == "empty-revoked" and state.checks == 3:
                return False
            return state.mode != "revoked" and not (state.mode == "late" and state.sends)

        request.state.check_run_delivery = check
        return context

    @asynccontextmanager
    async def session():
        state.sessions += 1
        try:
            yield None
        finally:
            state.sessions -= 1

    async def get_profile(self, ctx, key):
        if key == profile.fallback_profile_id:
            return SimpleNamespace(
                **{**vars(profile), "id": key, "fallback_profile_id": None, "model": "other"}
            )
        assert ctx is context and key == profile.id
        return profile

    async def get_route(self, ctx, key):
        assert ctx is context and key == route.id
        return route

    class Repository:
        get_provider_credential = get_route

    class Adapter:
        async def complete(self, resolved, target, request):
            state.sends.append((resolved, request))
            assert state.sessions == 0
            mark_dispatch()
            if state.mode == "timeout":
                raise TimeoutError
            content = "untrusted body" if state.mode == "invalid" else "VOICE"
            if state.mode in {"empty", "empty-revoked"}:
                content = ""
            reason = "stop" if content else "length"
            raw = {"choices": [{"message": {"content": content}, "finish_reason": reason}]}
            if state.mode != "unmetered":
                raw["usage"] = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
            return parse_response(json.dumps(raw).encode(), resolved, target)

    class Quota:
        @asynccontextmanager
        async def reserve(self, *args, **kwargs):
            if state.mode == "direct-quota":
                raise QuotaError("RATE_LIMITED")
            raise ModelAttemptBudgetError(state.mode, "private admission details")
            yield

    class NoDispatchHook:
        async def generate_resolved(self, ctx, plan, request):
            state.sends.append(request)
            raise AssertionError("A generator without the dispatch guard cannot be used.")

    class BrokenGenerator:
        async def generate_resolved(self, ctx, plan, request, *, before_provider_attempt):
            if state.mode == "duplicate":
                await before_provider_attempt()
                state.sends.append(request)
                await before_provider_attempt()
            return ModelResponse(content="VOICE", provider="fake", model="test")

    async def generator(request):
        if state.mode == "unsupported":
            return NoDispatchHook()
        if state.mode in {"duplicate", "skipped"}:
            return BrokenGenerator()
        registry = ProviderRegistry()
        monkeypatch.setattr(registry, "resolve", lambda _: Adapter())
        quota = (
            Quota()
            if state.mode in {"direct-quota", "RATE_LIMITED", "WORKSPACE_COST_LIMIT", "private"}
            else None
        )
        return SessionScopedModelGenerator(
            session, lambda _: ModelGatewayService(Repository(), registry, workspace_quota=quota)
        )

    monkeypatch.setattr(SqlAlchemyModelGatewayRepository, "get_model_profile", get_profile)
    monkeypatch.setattr(SqlAlchemyModelGatewayRepository, "get_enabled_route", get_route)
    monkeypatch.setattr(planner, "get_citation_qa_generator", generator)
    app = FastAPI()
    app.state.db_session_factory = session
    app.include_router(planner.router, prefix="/api/v1/workspaces/{workspace_id}/evaluation")
    app.dependency_overrides[planner.get_agent_run_workspace_context] = authorize
    install_error_handlers(app)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://inmemory") as client:

        async def post(mode):
            state.mode = mode
            return await client.post(
                f"/api/v1/workspaces/{ws}/evaluation/intent-plan",
                json={
                    "goal": "Voice latency",
                    "model_consent": True,
                    "model_profile_id": str(profile.id),
                },
            )

        state.post = post
        yield state


@pytest.mark.parametrize(
    ("mode", "status", "code", "sends"),
    [
        ("revoked", 403, "FORBIDDEN", 0),
        ("late", 403, "FORBIDDEN", 1),
        ("empty-revoked", 403, "FORBIDDEN", 1),
        ("expired", 403, "FORBIDDEN", 1),
        ("drift", 409, "EVALUATION_PLANNER_MODEL_CHANGED", 0),
        ("disabled", 409, "EVALUATION_PLANNER_MODEL_CHANGED", 0),
        ("RATE_LIMITED", 429, "RATE_LIMITED", 0),
        ("direct-quota", 429, "RATE_LIMITED", 0),
        ("WORKSPACE_COST_LIMIT", 429, "WORKSPACE_COST_LIMIT", 0),
        ("private", 503, "WORKSPACE_QUOTA_UNAVAILABLE", 0),
        ("timeout", 409, "UNKNOWN_OUTCOME", 1),
        ("duplicate", 409, "UNKNOWN_OUTCOME", 1),
        ("skipped", 409, "UNKNOWN_OUTCOME", 0),
        ("unsupported", 503, "EVALUATION_PLANNER_MODEL_UNAVAILABLE", 0),
        ("viewer", 403, "FORBIDDEN", 0),
    ],
)
async def test_dispatch_boundaries(gateway, mode, status, code, sends):
    if mode == "viewer":
        gateway.context.permissions = {"workspace_read", "evaluation_read"}
    if mode == "timeout":
        gateway.profile.fallback_profile_id = uuid4()
    response = await gateway.post(mode)
    assert len(gateway.sends) == sends
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert "private admission details" not in response.text
    assert "meter" not in response.json()
    if code == "RATE_LIMITED":
        assert response.headers["Retry-After"] == "1"
    if mode == "timeout":
        assert gateway.sends[0][0].id == gateway.profile.id


@pytest.mark.parametrize(
    ("mode", "status", "task"),
    [
        ("ok", "OK", "VOICE"),
        ("invalid", "CLARIFY", "CLARIFY"),
        ("empty", "EMPTY_RESPONSE", "CLARIFY"),
        ("unmetered", "OK", "VOICE"),
    ],
)
async def test_real_receipt_without_network(gateway, mode, status, task):
    response = await gateway.post(mode)
    assert response.status_code == 200, response.text
    data = response.json()
    assert (data["task"], data["status"], data["source"]) == (task, status, "model")
    assert data["meter"] == (dict.fromkeys(_METER) if mode == "unmetered" else _METER)
    assert data["matches"] is data["recipe"] is None
    assert "untrusted body" not in response.text and "Voice latency" not in response.text
    assert len(gateway.sends) == 1 and gateway.checks == 3
    resolved, request = gateway.sends[0]
    assert resolved.id == gateway.profile.id and not resolved.fallback_profile_id
    assert resolved.max_tokens == 64 and resolved.timeout_seconds == 12
    assert not request.tools and request.retry_policy.max_attempts == 1
    assert [m.content for m in request.messages] == [MODEL_INSTRUCTION, "Voice latency"]


@pytest.mark.parametrize("model", ["gpt-5-mini", "deepseek-v4.1-flash-1214"])
async def test_valid_profiles_survive_planning_policy(gateway, model):
    gateway.profile.model = model
    if model == "gpt-5-mini":
        gateway.route.provider = "openai"
        gateway.route.base_url = None
    else:
        gateway.profile.capabilities["aliyun_deepseek_non_thinking"] = True
    response = await gateway.post("ok")
    assert response.status_code == 200, response.text
    assert len(gateway.sends) == 1
    profile, request = gateway.sends[0]
    options = resolve_options(profile, gateway.route, request, stream=False)
    if model == "gpt-5-mini":
        assert sampling_options(profile, gateway.route, options) == {"max_completion_tokens": 64}
    else:
        assert request.request_mode == AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING
        assert options == {"enable_thinking": False}


async def test_explicit_reasoning_and_stricter_limits_are_preserved(gateway):
    gateway.profile.model = "deepseek-v4.1-flash-1214"
    gateway.profile.max_tokens = 32
    gateway.profile.temperature = Decimal("0.2")
    gateway.profile.timeout_seconds = Decimal("3")
    gateway.profile.capabilities.update(
        aliyun_deepseek_non_thinking=True, reasoning_modes=["high"], reasoning_mode="high"
    )
    gateway.route.base_url = "https://fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    response = await gateway.post("ok")
    assert response.status_code == 200, response.text
    [(profile, request)] = gateway.sends
    assert (profile.max_tokens, profile.timeout_seconds, profile.temperature) == (
        32,
        3,
        Decimal("0.2"),
    )
    assert request.request_mode == AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
    assert resolve_options(profile, gateway.route, request, stream=False) == {
        "enable_thinking": True,
        "reasoning_effort": "high",
    }
