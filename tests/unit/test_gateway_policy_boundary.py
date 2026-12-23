"""G9 offline policy boundaries. Real publication/parse paths, synthetic storage only."""

import json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn
from apps.api.schemas.agent_runs import AgentRunCreateRequest
from packages.agent_runtime import publish
from packages.agent_runtime.frozen import parse_frozen_agent_spec
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.adapters.openai_compatible.request import build_request
from packages.model_gateway.capabilities import capabilities_from_mapping
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
)
from packages.model_gateway.errors import ModelGatewayError
from packages.model_gateway.gateway import ModelGatewayService
from packages.model_gateway.models import ModelProfile
from packages.model_gateway.registry import ProviderRegistry
from packages.wiki.contracts import freeze_plan, thaw_plan
from tests.unit.test_provider_egress_binding import _agent, _context, _credential

BASE = "https://api.deepseek.com/v1"
TEXT = (ModelMessage("user", "synthetic"),)
POLICY = {
    "gateway_adapter": "native",
    "reasoning_mode": "off",
    "reasoning_modes": ["off", "low"],
    "stream_usage": False,
    "max_output_tokens": 256,
    "explicit_prompt_cache": False,
}


@pytest.mark.parametrize(
    "invalid",
    [
        {"gateway_adapter": "Native"},
        {"gateway_adapter": ["native"]},
        {"gateway_adapter": ""},
        {"reasoning_mode": "low", "reasoning_modes": ["off"]},
        {"reasoning_mode": "off"},
        {"reasoning_mode": False},
        {"reasoning_modes": "low"},
        {"reasoning_modes": ["off", "auto"]},
        {"reasoning_modes": ["default"]},
        {"reasoning_modes": [1]},
        {"stream_usage": 0},
        {"stream_usage": "false"},
        {"max_output_tokens": True},
        {"max_output_tokens": 0},
        {"max_output_tokens": 1.5},
        {"explicit_prompt_cache": 1},
    ],
)
def test_json_and_typed_policy_reject_the_same_invalid_values(invalid):
    with pytest.raises(ValueError):
        ModelCapabilities(**invalid)
    with pytest.raises(ValueError):
        capabilities_from_mapping(invalid)


@pytest.mark.parametrize("field", [*POLICY, "request_mode", "prefer_immediate_text"])
def test_policy_is_not_an_end_user_override(field):
    for schema, required in (
        (AgentRunCreateRequest, {}),
        (CoachTurn, {"client_token": "a" * 32}),
    ):
        valid = {"input_text": "synthetic", **required}
        schema.model_validate(valid)
        with pytest.raises(ValidationError) as caught:
            schema.model_validate({**valid, field: POLICY.get(field, True)})
        assert any(e["loc"] == (field,) for e in caught.value.errors())


def test_capabilities_do_not_alias_deserialized_json():
    raw = deepcopy(POLICY)
    raw["explicit_prompt_cache"] = True
    caps = capabilities_from_mapping(raw)
    raw["reasoning_modes"].clear()
    assert caps.reasoning_modes == ("off", "low")
    assert caps == ModelCapabilities(**{**POLICY, "explicit_prompt_cache": True})


@pytest.fixture
def draft(monkeypatch):
    workspace = uuid4()
    profiles, credentials = [], {}
    for adapter in ("native", "litellm"):
        credential = _credential(workspace_id=workspace, provider="deepseek", base_url=BASE)
        credentials[credential.id] = credential
        profiles.append(
            ModelProfile(
                id=uuid4(),
                workspace_id=workspace,
                provider_credential_id=credential.id,
                model="deepseek-flash",
                temperature=Decimal("0"),
                timeout_seconds=Decimal("5"),
                max_tokens=128,
                enabled=True,
                capabilities={
                    **deepcopy(POLICY),
                    "gateway_adapter": adapter,
                    "streaming": True,
                    "max_context_tokens": 64000,
                },
            )
        )
    profiles[0].fallback_profile_id = profiles[1].id
    by_id = {p.id: p for p in profiles}
    repository = SimpleNamespace(
        get_model_profile=AsyncMock(side_effect=lambda ctx, key: by_id[key]),
        get_provider_credential=AsyncMock(side_effect=lambda ctx, key: credentials[key]),
    )
    monkeypatch.setattr(publish, "SqlAlchemyModelGatewayRepository", lambda session: repository)
    service = publish.AgentPublishService(settings=publish.Settings.model_construct())
    service._resolve_knowledge = AsyncMock(return_value=())
    service._resolve_wiki_binding = AsyncMock(return_value=None)
    service._resolve_tools = AsyncMock(return_value=())
    session = SimpleNamespace(scalars=AsyncMock(return_value=[]))
    agent = _agent(workspace_id=workspace, model_profile_id=profiles[0].id)

    async def snapshot():
        spec, digest = await service._resolve_draft_spec(session, _context(workspace), agent)
        assert canonical_json_hash(spec) == digest
        return json.loads(json.dumps(spec)), digest

    return SimpleNamespace(
        snapshot=snapshot,
        workspace=workspace,
        profiles=profiles,
        credentials=list(credentials.values()),
    )


@pytest.mark.asyncio
async def test_both_frozen_routes_survive_json_wiki_and_live_profile_changes(draft, monkeypatch):
    spec, digest = await draft.snapshot()
    draft.profiles[1].capabilities["stream_usage"] = True
    _, changed = await draft.snapshot()
    assert changed != digest
    for p in draft.profiles:
        p.capabilities.clear()
    plan = parse_frozen_agent_spec(spec, workspace_id=draft.workspace).model_plan
    assert canonical_json_hash(spec) == digest
    assert thaw_plan(json.loads(json.dumps(freeze_plan(plan)))) == plan
    for p, name in zip(plan.chain, ("native", "litellm"), strict=True):
        monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "litellm" if name == "native" else "native")
        assert ProviderRegistry().name_for(p) == name
        assert p.capabilities == ModelCapabilities(
            **{**POLICY, "gateway_adapter": name, "streaming": True, "max_context_tokens": 64000}
        )


@pytest.mark.asyncio
async def test_historical_absence_does_not_mutate_snapshot_or_require_an_adapter(draft):
    spec, _ = await draft.snapshot()
    for model in (spec["model"], *spec["model"]["fallback_profiles"]):
        for field in POLICY:
            model["capabilities"].pop(field, None)
    before = canonical_json_hash(spec)
    plan = parse_frozen_agent_spec(spec, workspace_id=draft.workspace).model_plan
    assert canonical_json_hash(spec) == before
    for p in plan.chain:
        assert p.capabilities == ModelCapabilities(streaming=True, max_context_tokens=64000)


@pytest.mark.asyncio
async def test_unset_adapter_is_resolved_at_publication_not_reread_on_replay(draft, monkeypatch):
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "native")
    for profile in draft.profiles:
        profile.capabilities.pop("gateway_adapter")
    spec, _ = await draft.snapshot()
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "litellm")
    plan = parse_frozen_agent_spec(spec, workspace_id=draft.workspace).model_plan
    assert [ProviderRegistry().name_for(p) for p in plan.chain] == ["native", "native"]


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("invalid", ["adapter", "undeclared", "endpoint", "limit", "model"])
async def test_invalid_primary_or_fallback_fails_publication_and_parse(draft, index, invalid):
    spec, _ = await draft.snapshot()
    model = (spec["model"], *spec["model"]["fallback_profiles"])[index]
    profile = draft.profiles[index]
    if invalid == "endpoint":
        impostor = "https://api.deepseek.com.invalid/v1"
        draft.credentials[index].base_url = impostor
        model["provider_egress"]["base_url"] = impostor
    elif invalid == "model":
        profile.model = model["model"] = "synthetic-unlisted"
    else:
        patch = {
            "adapter": {"gateway_adapter": "remote"},
            "undeclared": {"reasoning_modes": ["low"], "reasoning_mode": "off"},
            "limit": {"max_output_tokens": 127},
        }[invalid]
        profile.capabilities.update(patch)
        model["capabilities"].update(patch)
    with pytest.raises(AgentHubError):
        await draft.snapshot()
    with pytest.raises(AgentHubError) as caught:
        parse_frozen_agent_spec(spec, workspace_id=draft.workspace)
    assert caught.value.code == "AGENT_VERSION_MODEL_BINDING_INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_name", ["native", "litellm"])
async def test_even_matching_live_and_frozen_impostor_are_blocked_before_send(
    draft, adapter_name, monkeypatch
):
    spec, _ = await draft.snapshot()
    plan = parse_frozen_agent_spec(spec, workspace_id=draft.workspace).model_plan
    credential = draft.credentials[0]
    credential.base_url = "https://api.deepseek.com.invalid/v1"
    primary = replace(
        plan.primary,
        capabilities=replace(plan.primary.capabilities, gateway_adapter=adapter_name),
        provider_egress=replace(plan.primary.provider_egress, base_url=credential.base_url),
    )
    plan = replace(plan, primary=primary, fallbacks=())
    repository = SimpleNamespace(get_provider_credential=AsyncMock(return_value=credential))
    registry = ProviderRegistry()
    adapter = SimpleNamespace(complete=AsyncMock(side_effect=AssertionError("unexpected send")))
    monkeypatch.setattr(registry, "resolve", lambda profile: adapter)
    gateway = ModelGatewayService(repository, registry)
    with pytest.raises(ModelGatewayError):
        await gateway.generate_resolved(_context(draft.workspace), plan, ModelRequest(TEXT))
    adapter.complete.assert_not_awaited()


@pytest.mark.parametrize("mode", ["off", "low", "high"])
@pytest.mark.parametrize("stream", [False, True])
def test_fixed_deepseek_policy_reaches_wire_without_profile_fields(draft, mode, stream):
    profile, credential = draft.profiles[0], draft.credentials[0]
    profile.capabilities.update(reasoning_mode=mode, reasoning_modes=[mode])
    body = build_request(profile, credential, ModelRequest(TEXT), stream=stream)
    assert not POLICY.keys() & body.keys()
    assert "stream_options" not in body
    if mode == "off":
        assert body["thinking"] == {"type": "disabled"}
        assert "reasoning_effort" not in body
    else:
        assert body["reasoning_effort"] == mode
        assert "thinking" not in body


@pytest.mark.parametrize("mode", [None, "auto", "default"])
def test_default_policy_preserves_explicit_request_and_gateway_preference(draft, mode):
    profile, credential = draft.profiles[0], draft.credentials[0]
    profile.capabilities = ModelCapabilities(reasoning_mode=mode, stream_usage=False)
    request = ModelRequest(TEXT, prefer_immediate_text=True)
    body = build_request(profile, credential, request, stream=True)
    if mode == "auto":
        # Auto cannot invent an undeclared off capability from a hint.
        assert "thinking" not in body and "reasoning_effort" not in body
    else:
        assert body["thinking"] == {"type": "disabled"}
    assert "stream_options" not in body
    assert not POLICY.keys() & body.keys()
    profile.model = "deepseek-v4.1-flash-1017"
    credential.provider = "openai-compatible"
    credential.base_url = "https://synthetic.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    request = ModelRequest(TEXT, request_mode=AliyunDeepSeekRequestMode.NON_THINKING)
    body = build_request(profile, credential, request, stream=False)
    assert body["enable_thinking"] is False
    assert "stream_options" not in body


@pytest.mark.parametrize("stream", [True, False])
def test_declared_fixed_mode_cannot_authorize_an_unverified_route(draft, stream):
    profile, credential = draft.profiles[0], draft.credentials[0]
    profile.capabilities = ModelCapabilities(**POLICY)
    credential.base_url = "https://api.deepseek.com.invalid/v1"
    with pytest.raises(ModelGatewayError):
        build_request(profile, credential, ModelRequest(TEXT), stream=stream)


@pytest.mark.parametrize(
    ("provider", "model", "base", "unsupported"),
    [
        ("openai", "o3-mini", "https://api.openai.com/v1", "off"),
        ("openai-compatible", "o3-mini", "https://api.openai.com/v1", "low"),
        ("openai", "o3-mini", "https://api.openai.com.invalid/v1", "high"),
        (
            "openai-compatible",
            "deepseek-v4.1-flash-1214",
            "https://synthetic.cn-beijing.maas.aliyuncs.com.invalid/compatible-mode/v1",
            "low",
        ),
    ],
)
def test_supported_mode_on_one_route_is_not_portable(draft, provider, model, base, unsupported):
    profile, credential = draft.profiles[0], draft.credentials[0]
    credential.provider, credential.base_url = provider, base
    profile.model = model
    profile.capabilities.update(reasoning_modes=[unsupported], reasoning_mode=unsupported)
    with pytest.raises(ModelGatewayError):
        build_request(profile, credential, ModelRequest(TEXT), stream=False)


def test_openai_fixed_effort_does_not_mix_incompatible_sampling_parameters(draft):
    profile, credential = draft.profiles[0], draft.credentials[0]
    credential.provider, credential.base_url = "openai", "https://api.openai.com/v1"
    profile.model = "o3-mini"
    profile.temperature = Decimal("1")
    profile.capabilities.update(reasoning_modes=["high"], reasoning_mode="high", stream_usage=True)
    body = build_request(profile, credential, ModelRequest(TEXT), stream=True)
    assert body["reasoning_effort"] == "high"
    assert body["max_completion_tokens"] == profile.max_tokens
    assert "max_tokens" not in body and "temperature" not in body
    assert body["stream_options"]["include_usage"] is True


@pytest.mark.asyncio
async def test_publish_rejects_route_that_cannot_encode_its_sampling_policy(draft):
    profile, credential = draft.profiles[0], draft.credentials[0]
    credential.provider, credential.base_url = "openai", "https://api.openai.com/v1"
    profile.model = "o3-mini"
    profile.temperature = Decimal("1")
    profile.capabilities.update(reasoning_modes=["high"], reasoning_mode="high")
    await draft.snapshot()
    profile.temperature = Decimal("0")
    with pytest.raises(ModelGatewayError):
        build_request(profile, credential, ModelRequest(TEXT), stream=False)
    with pytest.raises(AgentHubError):
        await draft.snapshot()
