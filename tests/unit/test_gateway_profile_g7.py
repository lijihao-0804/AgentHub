"""Offline control-plane declarations and untrusted Coach/Run input."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from apps.api.coach_input import CoachTurn
from apps.api.schemas.agent_runs import AgentRunCreateRequest
from apps.api.schemas.product_control_plane import (
    ModelProfileCreateRequest,
    ModelProfilePatchRequest,
    ModelProfileResponse,
)
from apps.api.schemas.threads import ThreadTurnCreateRequest
from packages.control_plane.product_control_plane import ProductControlPlaneService
from packages.control_plane.rbac import WORKSPACE_ADMIN_PERMISSIONS
from packages.core.errors.exceptions import AgentHubError

WORKSPACE = uuid4()
ADMIN = SimpleNamespace(
    workspace_id=str(WORKSPACE),
    permissions=WORKSPACE_ADMIN_PERMISSIONS,
    user_id=str(uuid4()),
    organization=SimpleNamespace(organization_id=str(uuid4())),
    request_id="profile-write",
)
PROFILE = {
    "provider_credential_id": uuid4(),
    "model": "deepseek-flash",
    "timeout_seconds": 30,
    "max_tokens": 512,
}
TURN = {"input_text": "hello", "client_token": "a" * 32}
MODES = {"reasoning_mode": "low", "reasoning_modes": ["low", "high"]}


def _session(provider="deepseek", base_url="https://api.deepseek.com"):
    row = SimpleNamespace(
        _mapping={
            "id": PROFILE["provider_credential_id"],
            "workspace_id": WORKSPACE,
            "provider": provider,
            "base_url": base_url,
        }
    )
    return SimpleNamespace(
        execute=AsyncMock(
            return_value=Mock(
                one_or_none=Mock(return_value=row), scalar_one=Mock(return_value="read committed")
            )
        ),
        scalar=AsyncMock(),
        commit=AsyncMock(),
        add=Mock(),
    )


@pytest.mark.parametrize("adapter", ["native", "litellm", None])
@pytest.mark.parametrize("mode", ["auto", "default", "low", "high", "off", None])
def test_profile_wire_round_trip(adapter, mode):
    caps = {
        "gateway_adapter": adapter,
        "reasoning_mode": mode,
        "reasoning_modes": ["off", "low", "high"],
        "max_output_tokens": 512,
        "stream_usage": False,
        "explicit_prompt_cache": True,
        "streaming": True,
        "max_context_tokens": 8192,
    }
    payload = ModelProfileCreateRequest(**PROFILE, capabilities=caps)
    assert payload.model_dump()["capabilities"] == caps
    assert ModelProfilePatchRequest(capabilities=caps).model_dump(exclude_unset=True) == {
        "capabilities": caps
    }


def test_legacy_declarations_are_not_backfilled():
    payload = ModelProfileCreateRequest(**PROFILE).model_dump()
    assert payload["capabilities"] == {}
    assert ModelProfilePatchRequest(enabled=False).model_dump(exclude_unset=True) == {
        "enabled": False
    }
    payload["capabilities"] = {"streaming": True}
    response = ModelProfileResponse(
        **payload, workspace_id=WORKSPACE, id=uuid4(), created_at="2026-01-01T00:00:00Z"
    )
    assert response.capabilities == {"streaming": True}


@pytest.mark.parametrize(
    "caps",
    [
        None,
        {"gateway_adapter": "other"},
        {"reasoning_mode": "low"},
        {"reasoning_mode": "off", "reasoning_modes": ["high"]},
        {"reasoning_modes": ["auto"]},
        {"reasoning_modes": ["default"]},
        {"reasoning_modes": ["low", "low"]},
        {"reasoning_modes": ("low",)},
        {"stream_usage": 1},
        {"stream_usage": "false"},
        {"explicit_prompt_cache": 1},
        {"max_output_tokens": True},
        {"max_output_tokens": 0},
        {"max_output_tokens": 511},
        {"max_output_tokens": 1024, "max_context_tokens": 512},
        {"context_metadata": {"base_url": "synthetic"}},
    ],
)
def test_reject_invalid_profile_input(caps):
    with pytest.raises(ValidationError):
        ModelProfileCreateRequest(**PROFILE, capabilities=caps)
    with pytest.raises(ValidationError):
        ModelProfilePatchRequest(max_tokens=512, capabilities=caps)


@pytest.mark.parametrize(
    "field",
    [
        "base_url",
        "api_base",
        "api_key",
        "secret",
        "extra_body",
        "extra_headers",
        "capabilities",
        "gateway_adapter",
        "reasoning_mode",
        "reasoning_modes",
        "stream_usage",
        "max_output_tokens",
        "request_mode",
        "prefer_immediate_text",
        "prefer_balanced_text",
        "provider_credential_id",
    ],
)
def test_untrusted_conversation_cannot_choose_route_or_controls(field):
    extra = {field: "synthetic"}
    with pytest.raises(ValidationError):
        AgentRunCreateRequest(input="hello", **extra)
    with pytest.raises(ValidationError):
        ThreadTurnCreateRequest(**TURN, **extra)
    with pytest.raises(ValidationError):
        CoachTurn(**TURN, **extra)
    with pytest.raises(ValidationError):
        CoachTurn(**TURN, page_context={"problem_id": 1, **extra})
    sample = {"type": "example", "kind": "array", "input": [0, 1]}
    event = {"run_id": str(uuid4()), "block": 0, "frame": 0, "sample": sample}
    CoachTurn(**TURN, presentation="interactive-v1", view_event=event)
    with pytest.raises(ValidationError):
        CoachTurn(
            **TURN,
            presentation="interactive-v1",
            view_event={**event, "sample": {**sample, **extra}},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["api_key", "base_url", "extra_body", "secret", "headers"])
async def test_only_profile_fields_and_no_credentials_in_metadata(key):
    service = ProductControlPlaneService()
    session = _session()
    extra = {key: "synthetic-private"}
    with pytest.raises(ValidationError):
        ModelProfilePatchRequest(**extra)
    with pytest.raises(ValidationError):
        ModelProfilePatchRequest(capabilities=extra)
    metadata = {
        "schema_version": 1,
        "deployment_id": "test",
        "resolved_model": "test",
        "source_version": "v1",
        "source_records": [{"nested": [extra]}],
    }
    values = ModelProfileCreateRequest(**PROFILE).model_dump()
    for fields in (
        extra,
        {"capabilities": extra},
        {"capabilities": {"context_metadata": metadata}},
    ):
        with pytest.raises(AgentHubError) as caught:
            await service.create_model_profile(session, ADMIN, {**values, **fields})
        assert caught.value.status_code == 422
        assert "synthetic-private" not in str(caught.value)
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_effective_patch_is_checked_without_loading_secret_or_mutating_on_failure():
    service = ProductControlPlaneService()
    session = _session()
    caps = {**MODES, "max_output_tokens": 512}
    values = ModelProfileCreateRequest(**PROFILE, capabilities=caps).model_dump()
    profile = await service.create_model_profile(session, ADMIN, values)
    assert profile.capabilities == caps
    query = session.execute.await_args.args[0]
    assert not any("secret" in column.name for column in query.selected_columns)
    assert "provider_credentials.workspace_id =" in str(query)
    profile.id = uuid4()
    session.scalar.return_value = profile
    for change in (
        {"model": "other"},
        {"max_tokens": 513},
        {"capabilities": {"reasoning_mode": "high"}},
    ):
        with pytest.raises(AgentHubError, match="invalid"):
            await service.patch_model_profile(session, ADMIN, profile.id, change)
    assert profile.model == PROFILE["model"] and profile.max_tokens == 512
    assert profile.capabilities == caps
    session.commit.assert_awaited_once()
    await service.patch_model_profile(session, ADMIN, profile.id, {"enabled": False})
    assert profile.enabled is False and profile.capabilities == caps


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,url,model,mode",
    [
        ("deepseek", "https://proxy.invalid/v1", "deepseek-flash", "low"),
        ("openai", None, "o3", "off"),
        (
            "openai-compatible",
            "https://x.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            "deepseek-v4.1-flash-1017",
            "high",
        ),
    ],
)
async def test_unverified_mode_is_rejected_even_when_not_selected(provider, url, model, mode):
    session = _session(provider, url)
    values = ModelProfileCreateRequest(
        **{**PROFILE, "model": model},
        capabilities={
            "reasoning_mode": "auto",
            "reasoning_modes": [mode],
        },
    ).model_dump()
    with pytest.raises(AgentHubError) as caught:
        await ProductControlPlaneService().create_model_profile(session, ADMIN, values)
    assert caught.value.code == "INVALID_MODEL_PROFILE"
    session.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,url,model,mode",
    [
        ("openai", None, "o3", "high"),
        (
            "openai-compatible",
            "https://x.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            "deepseek-v4.1-flash-1214",
            "off",
        ),
    ],
)
async def test_fixed_mode_for_verified_route(provider, url, model, mode):
    caps = {"reasoning_mode": mode, "reasoning_modes": [mode], "stream_usage": False}
    values = ModelProfileCreateRequest(
        **{**PROFILE, "model": model, "temperature": 1}, capabilities=caps
    )
    profile = await ProductControlPlaneService().create_model_profile(
        _session(provider, url), ADMIN, values.model_dump()
    )
    assert profile.capabilities == caps


@pytest.mark.asyncio
async def test_legacy_direct_profile_and_cross_workspace_rebinding():
    service = ProductControlPlaneService()
    session = _session()
    values = ModelProfileCreateRequest(**PROFILE).model_dump()
    del values["capabilities"]
    profile = await service.create_model_profile(session, ADMIN, values)
    profile.id = uuid4()
    profile.capabilities = {}
    session.scalar.return_value = profile
    session.execute.return_value.one_or_none.return_value = None
    with pytest.raises(AgentHubError) as caught:
        await service.patch_model_profile(
            session, ADMIN, profile.id, {"provider_credential_id": uuid4()}
        )
    assert caught.value.status_code == 404
    assert profile.provider_credential_id == PROFILE["provider_credential_id"]
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_permissions_precede_all_lookups():
    service = ProductControlPlaneService()
    viewer = SimpleNamespace(workspace_id=str(WORKSPACE), permissions={"workspace_read"})
    editor = SimpleNamespace(workspace_id=str(WORKSPACE), permissions={"agent_edit"})
    with pytest.raises(AgentHubError, match="permission"):
        await service.create_model_profile(None, viewer, PROFILE)
    with pytest.raises(AgentHubError, match="permission"):
        await service.patch_model_profile(None, viewer, uuid4(), {"capabilities": MODES})
    with pytest.raises(AgentHubError, match="permission"):
        await service.patch_provider_credential(None, editor, uuid4(), {"base_url": None})
