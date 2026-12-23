"""Offline publication, evaluation replay and pre-policy snapshot compatibility."""

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime import publish
from packages.agent_runtime.frozen import parse_frozen_agent_spec, verified_agent_spec
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from tests.unit.test_provider_egress_binding import (
    _agent,
    _context,
    _legacy_spec,
    _publication_model,
)

DEFAULTS = {
    "gateway_adapter": "native",
    "reasoning_mode": "default",
    "reasoning_modes": [],
    "stream_usage": True,
    "max_output_tokens": None,
    "explicit_prompt_cache": False,
}


@pytest.mark.parametrize("schema", range(1, 6))
def test_old_version_never_resolves_defaults_or_rewrites_hash(schema, monkeypatch):
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "invalid-during-replay")
    agent, raw = _legacy_spec(schema)
    assert DEFAULTS.keys().isdisjoint(raw["model"]["capabilities"])
    original = deepcopy(raw)
    version = SimpleNamespace(
        workspace_id=agent.workspace_id,
        resolved_spec=raw,
        spec_schema_version=schema,
        resolved_spec_hash=canonical_json_hash(raw),
    )
    caps = verified_agent_spec(version).model_plan.primary.capabilities
    assert caps.gateway_adapter is caps.reasoning_mode is caps.max_output_tokens is None
    assert caps.stream_usage and not caps.explicit_prompt_cache and not caps.reasoning_modes
    assert raw == original
    assert canonical_json_hash(raw) == version.resolved_spec_hash


@pytest.mark.parametrize("override", [{"stream_usage": False}, {"reasoning_mode": "default"}])
def test_explicit_policy_survives_two_part_projection(override, monkeypatch):
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "native")
    (profile, _), providers, _ = _publication_model(workspace_id=uuid4(), primary_url=None)
    profile = replace(profile, capabilities=replace(profile.capabilities, **override))
    model = publish._model_snapshot(((profile,), providers), {"max_attempts": 1}, adaptive=False)
    assert "provider_egress" not in model
    assert {key: model["capabilities"][key] for key in DEFAULTS} == {**DEFAULTS, **override}


@pytest.mark.parametrize("mode", ["auto", "low"])
def test_model_chain_policy_survives_json_and_registry_change(mode, monkeypatch):
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "native")
    workspace = uuid4()
    (primary, backup), providers, egress = _publication_model(
        workspace_id=workspace, primary_url=None, fallback_url="https://api.deepseek.com/v1"
    )
    agent = _agent(workspace_id=workspace, model_profile_id=primary.id)
    providers[backup.id] = "deepseek"
    backup = replace(
        backup,
        model="deepseek-flash",
        capabilities=replace(
            backup.capabilities,
            gateway_adapter="litellm",
            reasoning_mode=mode,
            reasoning_modes=("off", "low"),
            stream_usage=False,
            max_output_tokens=256,
        ),
    )
    primary = replace(
        primary, capabilities=replace(primary.capabilities, explicit_prompt_cache=True)
    )
    model = ((primary, backup), providers, egress)
    raw = publish._resolved_spec(agent=agent, model=model, tools=())
    caps = raw["model"]["capabilities"]
    assert {key: caps[key] for key in DEFAULTS} == {**DEFAULTS, "explicit_prompt_cache": True}
    assert raw["model"]["fallback_profiles"][0]["capabilities"]["reasoning_modes"] == ["off", "low"]
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "litellm")
    republished = publish._resolved_spec(agent=agent, model=model, tools=())
    assert canonical_json_hash(republished) != canonical_json_hash(raw)
    plan = parse_frozen_agent_spec(json.loads(json.dumps(raw)), workspace_id=workspace).model_plan
    assert plan.primary.capabilities.gateway_adapter == "native"
    assert plan.primary.capabilities.explicit_prompt_cache
    assert plan.fallbacks[0].capabilities == backup.capabilities
    for item, original in zip(plan.chain, model[0], strict=True):
        assert (
            item.id == original.id
            and item.provider_credential_id == original.provider_credential_id
        )
        assert (
            item.timeout_seconds == original.timeout_seconds
            and item.max_tokens == original.max_tokens
        )
        assert item.provider_egress == egress[item.id]


@pytest.mark.parametrize("change", [{"reasoning_mode": "high"}, {"max_output_tokens": 127}])
def test_invalid_frozen_policy_is_rejected(change):
    agent, raw = _legacy_spec(2)
    raw["model"]["capabilities"].update(change)
    with pytest.raises(AgentHubError) as caught:
        parse_frozen_agent_spec(raw, workspace_id=agent.workspace_id)
    assert caught.value.code == "AGENT_VERSION_MODEL_BINDING_INVALID"


@pytest.mark.asyncio
async def test_publish_checks_backup_credential_before_freezing(monkeypatch):
    workspace = uuid4()
    (primary, backup), _, _ = _publication_model(workspace_id=workspace, primary_url=None)
    backup = replace(
        backup,
        model="deepseek-flash",
        capabilities=replace(backup.capabilities, reasoning_mode="low", reasoning_modes=("low",)),
    )
    resolver = SimpleNamespace(resolve_chain=AsyncMock(return_value=(primary, backup)))
    credential = SimpleNamespace(
        enabled=True, provider="deepseek", base_url="https://proxy.example/v1"
    )
    repo = SimpleNamespace(get_provider_credential=AsyncMock(return_value=credential))
    monkeypatch.setattr(publish, "ModelProfileResolver", lambda _: resolver)
    monkeypatch.setattr(publish, "SqlAlchemyModelGatewayRepository", lambda _: repo)
    agent = _agent(workspace_id=workspace, model_profile_id=primary.id)
    service = publish.AgentPublishService(settings=publish.Settings(_env_file=None, testing=True))
    session = SimpleNamespace(scalars=AsyncMock(return_value=[]))
    with pytest.raises(AgentHubError) as caught:
        await service._resolve_model(session, _context(workspace), agent)
    assert caught.value.code == "MODEL_PROFILE_DISABLED"
    assert repo.get_provider_credential.await_count == 2
    credential.base_url = "https://api.deepseek.com/v1"
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "litellm")
    resolution = await service._resolve_model(session, _context(workspace), agent)
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "native")
    snapshot = publish._model_snapshot(resolution, {"max_attempts": 1}, adaptive=False)
    assert snapshot["capabilities"]["gateway_adapter"] == "litellm"
    assert snapshot["fallback_profiles"][0]["capabilities"]["gateway_adapter"] == "litellm"
