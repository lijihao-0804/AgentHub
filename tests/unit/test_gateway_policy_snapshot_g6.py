"""Synthetic, offline checks of the formal gateway policy fingerprint."""

import json
from dataclasses import replace
from decimal import Decimal, localcontext
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.capabilities import capabilities_from_mapping
from packages.model_gateway.context_metadata import ContextMetadata
from packages.model_gateway.contracts import (
    PROVIDER_EGRESS_POLICY_VERSION,
    ModelCapabilities,
    ProviderEgress,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
    RetryPolicy,
)
from packages.model_gateway.policy_snapshot import gateway_snapshot


def _profile(model="deepseek-flash", url=None):
    return ResolvedModelExecutionProfile(
        id=uuid4(),
        workspace_id=uuid4(),
        provider_credential_id=uuid4(),
        provider="deepseek",
        model=model,
        temperature=Decimal("0.1250"),
        max_tokens=512,
        timeout_seconds=Decimal("20.00"),
        capabilities=ModelCapabilities(
            gateway_adapter="native",
            reasoning_mode="default",
            reasoning_modes=("low", "off"),
            streaming=True,
            max_context_tokens=8192,
            max_output_tokens=2048,
        ),
        provider_egress=ProviderEgress(PROVIDER_EGRESS_POLICY_VERSION, url),
    )


def test_chain_signature_covers_policy_without_deployment_identifiers():
    primary = _profile()
    backup = _profile("backup", "https://private.example.test/tenant-route")
    metadata = ContextMetadata(
        deployment_id="internal-deployment",
        source_version="internal-release",
        resolved_model="internal-alias",
        max_input_tokens=4096,
    )
    backup = replace(backup, capabilities=replace(backup.capabilities, context_metadata=metadata))
    plan = ResolvedModelExecutionPlan(primary, (backup,), RetryPolicy(2))
    result = gateway_snapshot(plan)
    assert result["comparable"] is True and result["reasons"] == []
    assert result["primary"]["model"] == primary.model
    assert result["fallbacks"][0]["context_limits"]["max_input_tokens"] == 4096
    assert result["retry_policy"] == {"max_attempts": 2}
    assert len(result["primary"]["endpoint_hash"]) == 64
    encoded = json.dumps(result)
    for item in plan.chain:
        for identifier in (item.id, item.workspace_id, item.provider_credential_id):
            assert str(identifier) not in encoded
    for forbidden in ("https:", "private.example", "tenant-route", "deepseek.com", "internal-"):
        assert forbidden not in encoded
    signature = result.pop("signature")
    assert signature == canonical_json_hash(json.loads(json.dumps(result)))
    assert signature != gateway_snapshot(replace(plan, retry_policy=RetryPolicy(1)))["signature"]


def test_stable_across_equivalent_decimals_modes_builtin_url_and_random_ids():
    profile = _profile()
    equivalent = replace(
        _profile(url="https://API.DEEPSEEK.COM:443/"),
        temperature=Decimal("0.125"),
        timeout_seconds=Decimal("2E1"),
        capabilities=replace(profile.capabilities, reasoning_modes=("off", "low")),
    )
    expected = gateway_snapshot(ResolvedModelExecutionPlan(profile))
    with localcontext() as ctx:
        ctx.prec = 2
        assert gateway_snapshot(ResolvedModelExecutionPlan(equivalent)) == expected


@pytest.mark.parametrize(
    "changes",
    [
        {"gateway_adapter": "litellm"},
        {"reasoning_mode": "off"},
        {"reasoning_mode": "auto"},
        {"reasoning_modes": ("low",)},
        {"streaming": False},
        {"stream_usage": False},
        {"max_output_tokens": 1024},
        {"explicit_prompt_cache": True},
    ],
)
def test_fallback_policy_changes_signature(changes):
    item = _profile("backup")
    plan = ResolvedModelExecutionPlan(_profile(), (item,))
    changed = replace(item, capabilities=replace(item.capabilities, **changes))
    updated = gateway_snapshot(replace(plan, fallbacks=(changed,)))
    assert updated["comparable"]
    assert updated["signature"] != gateway_snapshot(plan)["signature"]


def test_order_endpoint_budget_and_timeout_change_signature():
    a, b = _profile("a"), _profile("b")
    plan = ResolvedModelExecutionPlan(_profile(), (a, b))
    variants = [
        plan,
        replace(plan, fallbacks=(b, a)),
        replace(plan, fallbacks=(_profile("a", "https://example.test/v1"), b)),
        replace(plan, primary=replace(plan.primary, max_tokens=256)),
        replace(plan, primary=replace(plan.primary, timeout_seconds=Decimal("21"))),
    ]
    assert len({gateway_snapshot(item)["signature"] for item in variants}) == len(variants)


def test_historical_plan_is_not_backfilled_from_current_environment(monkeypatch):
    old = replace(
        _profile(),
        capabilities=capabilities_from_mapping({"streaming": True}),
        provider_egress=None,
    )
    plan = ResolvedModelExecutionPlan(_profile(), (old,))
    first = gateway_snapshot(plan)
    monkeypatch.setenv("AGENTHUB_MODEL_ADAPTER", "litellm")
    assert first == gateway_snapshot(plan)
    assert not first["comparable"]
    assert set(first["reasons"]) == {
        "fallbacks[0].gateway_adapter_not_frozen",
        "fallbacks[0].reasoning_mode_not_frozen",
        "fallbacks[0].provider_egress_not_frozen",
    }
    for key in ("endpoint_hash", "gateway_adapter", "reasoning_mode", "stream_usage"):
        assert first["fallbacks"][0][key] is None


def test_unresolved_builtin_is_incomparable():
    result = gateway_snapshot(ResolvedModelExecutionPlan(replace(_profile(), provider="offline")))
    assert not result["comparable"]
    assert result["reasons"] == ["primary.endpoint_unresolved"]
    assert result["primary"]["endpoint_hash"] is None


@pytest.mark.parametrize("field", ["gateway_adapter", "reasoning_mode"])
def test_partial_freeze_distinguishes_missing_from_explicit_default(field):
    original = _profile()
    partial = replace(original, capabilities=replace(original.capabilities, **{field: None}))
    result = gateway_snapshot(ResolvedModelExecutionPlan(partial))
    assert result["comparable"] is False
    assert result["reasons"] == [f"primary.{field}_not_frozen"]
    assert result["primary"][field] is None
    assert result["primary"]["stream_usage"] is None
    assert (
        result["signature"] != gateway_snapshot(ResolvedModelExecutionPlan(original))["signature"]
    )


def test_imported_url_labels_do_not_disclose_addresses():
    model = "https://example.test/model?param=synthetic"
    profile = replace(_profile(model, "https://example.test/v1"), provider="user@example.test")
    result = gateway_snapshot(ResolvedModelExecutionPlan(profile))
    assert "example.test" not in json.dumps(result)
    other = replace(profile, model=model + "-other")
    assert result["signature"] != gateway_snapshot(ResolvedModelExecutionPlan(other))["signature"]
