"""Short planning labels use a server-side task flag, never the goal's difficulty."""

from dataclasses import replace
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from apps.api.coach_plan import INSTRUCTION
from apps.api.evaluation_assistant import PlanIntent
from apps.api.routes.coach_intent_plan import _read
from packages.agent_runtime.intent_request import intent_request
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.intent_service import _classify_request
from packages.model_gateway.adapters.litellm.adapter import _request_payload
from packages.model_gateway.adapters.openai_compatible.request import build_request
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    CapabilityRequirements,
    ModelCapabilities,
    ModelRequest,
    ModelToolDefinition,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
    RetryPolicy,
    StructuredOutputSchema,
)
from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode
from packages.model_gateway.models import ProviderCredential
from packages.model_gateway.provider_policy import effective_mode, resolve_options

GOAL = "请严格证明两个奇数的和是偶数。"
BEIJING = "https://fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"


def route(provider="openai-compatible", mode="auto", modes=("off", "low", "high"), cap=64):
    model, base = {
        "deepseek": ("deepseek-flash", "https://api.deepseek.com"),
        "openai-compatible": ("deepseek-v4.1-flash-1214", BEIJING),
        "openai": ("gpt-5.1", None),
    }[provider]
    caps = ModelCapabilities(max_context_tokens=16384, reasoning_mode=mode, reasoning_modes=modes)
    profile = ResolvedModelExecutionProfile(
        id=UUID(int=1),
        workspace_id=UUID(int=2),
        provider_credential_id=UUID(int=3),
        provider=provider,
        model=model,
        temperature=Decimal(1),
        max_tokens=cap,
        timeout_seconds=Decimal(12),
        capabilities=caps,
    )
    return profile, ProviderCredential(provider=provider, base_url=base)


@pytest.mark.parametrize("cap", [64, 128])
@pytest.mark.parametrize(
    "provider,expected",
    [
        ("openai-compatible", {"enable_thinking": False}),
        ("deepseek", {"thinking": {"type": "disabled"}}),
        ("openai", {"reasoning_effort": "none"}),
    ],
)
def test_planning_classifies_without_solving_the_goal(cap, provider, expected):
    profile, credential = route(provider, cap=cap)
    plan = ResolvedModelExecutionPlan(profile)
    request = (
        _classify_request(plan, GOAL) if cap == 64 else intent_request(plan, INSTRUCTION, GOAL)
    )
    # Identical instructions, text and immediate preference alone do not change chat.
    ordinary = ModelRequest(request.messages, prefer_immediate_text=True)
    for stream in (False, True):
        assert (
            effective_mode(resolve_options(profile, credential, ordinary, stream=stream)) == "high"
        )
    assert resolve_options(profile, credential, request, stream=False) == expected
    body = build_request(profile, credential, request, stream=False)
    sdk = _request_payload(profile, credential, request)
    assert body["messages"] == sdk["messages"]
    assert body["messages"][-1] == {"role": "user", "content": GOAL}
    assert body["model"] == profile.model
    assert sdk["num_retries"] == 0
    for payload in (body, sdk):
        assert payload.get("max_completion_tokens", payload.get("max_tokens")) == cap
        merged = {**payload, **payload.get("extra_body", {})}
        keys = {"enable_thinking", "thinking", "reasoning_effort", "intent_classification"}
        assert {k: merged[k] for k in keys & merged.keys()} == expected


@pytest.mark.parametrize("mode", ["off", "low", "high", "default", None])
def test_explicit_or_legacy_mode_is_unchanged(mode):
    profile, credential = route(mode=mode)
    req = _classify_request(ResolvedModelExecutionPlan(profile), GOAL)
    assert effective_mode(resolve_options(profile, credential, req, stream=False)) == (
        mode or "default"
    )


def test_auto_without_declared_off_keeps_normal_policy_and_errors():
    for modes in (("low", "high"), ("low",)):
        profile, credential = route(modes=modes)
        req = _classify_request(ResolvedModelExecutionPlan(profile), GOAL)
        if "high" in modes:
            assert resolve_options(profile, credential, req, stream=False) == {
                "enable_thinking": True,
                "reasoning_effort": "high",
            }
        else:
            with pytest.raises(ModelGatewayError) as error:
                resolve_options(profile, credential, req, stream=False)
            assert error.value.code == ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH


def test_off_only_route_classifies_but_still_rejects_high_chat():
    profile, credential = route(modes=("off",))
    req = _classify_request(ResolvedModelExecutionPlan(profile), GOAL)
    assert resolve_options(profile, credential, req, stream=False) == {"enable_thinking": False}
    with pytest.raises(ModelGatewayError) as error:
        resolve_options(profile, credential, ModelRequest(req.messages), stream=False)
    assert error.value.code == ModelGatewayErrorCode.MODEL_CAPABILITY_MISMATCH


def test_classification_cannot_bypass_tools_selector_or_preserved_effort():
    profile, credential = route()
    req = _classify_request(ResolvedModelExecutionPlan(profile), GOAL)
    for other in (
        replace(req, tools=(ModelToolDefinition("lookup", {}),)),
        replace(req, response_schema=StructuredOutputSchema("value", {})),
        replace(req, required_capabilities=CapabilityRequirements(frozenset({"tool_calling"}))),
        replace(req, request_mode=AliyunDeepSeekRequestMode.SELECTOR_NON_THINKING),
    ):
        assert resolve_options(profile, credential, other, stream=False) == {}
    protected = replace(req, preserve_high_effort=True)
    assert effective_mode(resolve_options(profile, credential, protected, stream=False)) == "high"


def test_flag_is_strict_and_plan_stays_single_dispatch():
    profile, _ = route()
    plan = ResolvedModelExecutionPlan(profile)
    req = _classify_request(plan, GOAL)
    assert req.intent_classification and req.retry_policy.max_attempts == 1
    assert not ModelRequest(req.messages).intent_classification
    for value in (1, "true", None):
        with pytest.raises(TypeError, match="intent_classification"):
            replace(req, intent_classification=value)
    for other in (replace(plan, fallbacks=(profile,)), replace(plan, retry_policy=RetryPolicy(2))):
        with pytest.raises(ValueError, match="one route and attempt"):
            _classify_request(other, GOAL)


@pytest.mark.asyncio
async def test_planner_inputs_reject_client_effort_flag():
    with pytest.raises(ValidationError, match="extra_forbidden"):
        PlanIntent.model_validate({"goal": GOAL, "intent_classification": True})

    async def receive():
        return {
            "type": "http.request",
            "body": b'{"text":"chat","model_consent":true,"intent_classification":true}',
        }

    scope = {"type": "http", "headers": [(b"content-type", b"application/json")]}
    with pytest.raises(AgentHubError) as error:
        await _read(Request(scope, receive))
    assert error.value.status_code == 422
