"""Local route policy tests with synthetic credentials and no provider calls."""

import json
from uuid import uuid4

import pytest

from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.model_gateway.configured_route import (
    ConfiguredRouteError,
    build_gateway,
    load_route,
)


def _context():
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="g3", trace_id="g3"),
            organization_id=str(uuid4()),
            org_role="OWNER",
        ),
        workspace_id=str(uuid4()),
        workspace_role="DEVELOPER",
    )


def _endpoint(name):
    return {
        "name": name,
        "provider": "deepseek",
        "model": "deepseek-flash",
        "base_url": "https://api.deepseek.com/v1",
        "base_url_env": None,
        "api_key": None,
        "api_key_env": "TEST_TOKEN",
        "max_tokens": 64,
        "temperature": 0,
        "timeout_seconds": 5,
        "capabilities": {
            "tool_calling": False,
            "streaming": True,
            "structured_output": False,
            "vision": False,
            "max_context_tokens": 512,
        },
    }


def _load(tmp_path, fallback, primary=None):
    path = tmp_path / "route.json"
    data = {
        "schema_version": 1,
        "name": "local-rag",
        "retry_policy": {"max_attempts": 1},
        "primary": primary or _endpoint("primary"),
        "fallbacks": [fallback],
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return load_route(path, env={"TEST_TOKEN": "synthetic-only"}, env_file=tmp_path / "absent")


@pytest.mark.asyncio
async def test_route_policy_survives_profile_and_resolution(tmp_path):
    primary = _endpoint("primary")
    primary["capabilities"].update(
        gateway_adapter="native",
        reasoning_mode="low",
        reasoning_modes=["off", "low", "high"],
        stream_usage=False,
        max_output_tokens=64,
        explicit_prompt_cache=False,
        aliyun_deepseek_non_thinking=False,
    )
    fallback = _endpoint("backup")
    fallback["capabilities"].update(gateway_adapter="litellm", reasoning_mode="auto")
    route = _load(tmp_path, fallback, primary)
    ctx = _context()
    gateway, key = build_gateway(route, ctx, adapter=object())
    route.primary.capabilities["reasoning_modes"].clear()
    raw = await gateway.repository.get_model_profile(ctx, key)
    assert raw.capabilities == primary["capabilities"]
    backup = await gateway.repository.get_model_profile(ctx, raw.fallback_profile_id)
    assert backup.capabilities == fallback["capabilities"]
    first, second = await gateway.resolver.resolve_chain(ctx, key)
    assert first.capabilities.reasoning_modes == ("off", "low", "high")
    assert first.capabilities.reasoning_mode == "low"
    assert first.capabilities.stream_usage is False
    assert first.capabilities.max_output_tokens == 64
    assert second.capabilities.gateway_adapter == "litellm"
    assert second.capabilities.reasoning_mode == "auto"
    assert second.capabilities.stream_usage is True
    with pytest.raises(ConfiguredRouteError):
        build_gateway(route, ctx, adapter=object())


@pytest.mark.parametrize("mode", [None, "default", "auto"])
def test_legacy_unchanged_and_optional_defaults(tmp_path, mode):
    fallback = _endpoint("backup")
    fallback["capabilities"].update(
        gateway_adapter=None, reasoning_mode=mode, reasoning_modes=[], max_output_tokens=None
    )
    route = _load(tmp_path, fallback)
    assert route.primary.capabilities == _endpoint("primary")["capabilities"]
    assert route.fallbacks[0].capabilities == fallback["capabilities"]


@pytest.mark.parametrize(
    "invalid",
    [
        {"gateway_adapter": "Native"},
        {"gateway_adapter": []},
        {"reasoning_mode": "low"},
        {"reasoning_mode": "off", "reasoning_modes": ["high"]},
        {"reasoning_modes": ["auto"]},
        {"reasoning_modes": ["low", "low"]},
        {"reasoning_modes": [True]},
        {"reasoning_modes": "off"},
        {"reasoning_modes": None},
        {"stream_usage": 1},
        {"stream_usage": None},
        {"tool_calling": 0},
        {"vision": None},
        {"explicit_prompt_cache": "true"},
        {"aliyun_deepseek_non_thinking": 1},
        {"max_output_tokens": True},
        {"max_output_tokens": 64.0},
        {"max_output_tokens": 63},
        {"max_output_tokens": 513},
        {"max_context_tokens": 63},
        {"max_context_tokens": None},
        {"request_mode": "off"},
        {"extra_body": {}},
    ],
)
def test_invalid_fallback_policy_is_rejected(tmp_path, invalid):
    fallback = _endpoint("backup")
    fallback["capabilities"].update(invalid)
    with pytest.raises(ConfiguredRouteError, match="fallback 1") as exc:
        _load(tmp_path, fallback)
    assert "synthetic-only" not in str(exc.value)


@pytest.mark.parametrize("key", list(_endpoint("backup")["capabilities"]))
def test_old_required_fields_stay_required(tmp_path, key):
    fallback = _endpoint("backup")
    del fallback["capabilities"][key]
    with pytest.raises(ConfiguredRouteError):
        _load(tmp_path, fallback)


@pytest.mark.parametrize("mode", ["low", "auto"])
def test_declared_support_requires_actual_endpoint(tmp_path, mode):
    fallback = _endpoint("backup")
    fallback["base_url"] = "https://provider.invalid/v1"
    fallback["capabilities"].update(reasoning_modes=["low"], reasoning_mode=mode)
    with pytest.raises(ConfiguredRouteError, match="fallback 1"):
        _load(tmp_path, fallback)


def test_endpoint_cannot_override_policy_outside_capabilities(tmp_path):
    fallback = _endpoint("backup")
    fallback["gateway_adapter"] = "native"
    with pytest.raises(ConfiguredRouteError):
        _load(tmp_path, fallback)


def test_metadata_output_limit_remains_effective_without_flat_limit(tmp_path):
    fallback = _endpoint("backup")
    metadata = {
        "schema_version": 1,
        "deployment_id": "test-deployment",
        "resolved_model": fallback["model"],
        "source_version": "test-v1",
        "output_reserve_semantics": "INCLUDES_REASONING",
        "max_output_tokens": 64,
    }
    fallback["capabilities"]["context_metadata"] = metadata
    assert _load(tmp_path, fallback).fallbacks[0].capabilities["context_metadata"] == metadata
    fallback["max_tokens"] = 65
    with pytest.raises(ConfiguredRouteError, match="max_tokens"):
        _load(tmp_path, fallback)
