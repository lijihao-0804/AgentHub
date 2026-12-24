"""Offline STABLE route checks with synthetic native publication snapshots."""

from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from packages.agent_runtime.publish import _model_snapshot
from packages.core.canonical.json_hash import canonical_json_hash
from packages.model_gateway.contracts import (
    PROVIDER_EGRESS_POLICY_VERSION,
    ModelCapabilities,
    ProviderEgress,
)
from packages.model_gateway.profile_resolution import ResolvedModelProfile
from scripts import eval4_experiment as experiment
from scripts.eval4_runtime import COVERAGE, EFFICIENT, REVIEWED, STABLE, method_config

WORKSPACE = UUID(int=101)
ROUTE = "https://temporary.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"


def _version(label, *, host="temporary"):
    method = method_config(STABLE)
    profile = ResolvedModelProfile(
        id=UUID(int=102 if label == "baseline" else 103),
        workspace_id=WORKSPACE,
        provider_credential_id=UUID(int=104),
        model="deepseek-v4.1-flash-1214",
        temperature=Decimal("0.1"),
        max_tokens=3072,
        timeout_seconds=Decimal("110"),
        fallback_profile_id=None,
        capabilities=ModelCapabilities(
            gateway_adapter="native",
            max_context_tokens=8192,
            max_output_tokens=3072,
            reasoning_mode="low",
            reasoning_modes=("off", "low", "high"),
        ),
    )
    route = ProviderEgress(PROVIDER_EGRESS_POLICY_VERSION, ROUTE.replace("temporary", host))
    spec = {
        "spec_schema_version": 2,
        "prompt": {"system_prompt": method["prompts"][label], "prompt_version": 1},
        "model": _model_snapshot(
            ((profile,), {profile.id: "openai-compatible"}, {profile.id: route}),
            {"max_attempts": 1},
            adaptive=False,
        ),
        "tools": [],
        "runtime": {},
        "retrieval": {"knowledge_bindings": []},
    }
    return SimpleNamespace(
        workspace_id=WORKSPACE,
        spec_schema_version=2,
        resolved_spec=spec,
        resolved_spec_hash=canonical_json_hash(spec),
    )


def test_explicit_coverage_version_only_changes_the_challenger_prompt():
    before, after = method_config(STABLE), method_config(COVERAGE)
    prompt = after["prompts"]["candidate"]
    assert prompt != before["prompts"]["candidate"]
    before["prompts"]["candidate"] = prompt
    assert after == before
    spec = _version("candidate").resolved_spec
    with pytest.raises(ValueError):
        experiment._check_reviewed_version("candidate", spec, COVERAGE)
    spec["prompt"]["system_prompt"] = prompt
    assert experiment._check_reviewed_version("candidate", spec, COVERAGE)
    with pytest.raises(ValueError):
        experiment._check_reviewed_version("candidate", spec, STABLE)
    spec["model"]["timeout_seconds"] = 90
    with pytest.raises(ValueError):
        experiment._check_reviewed_version("candidate", spec, COVERAGE)


@pytest.mark.parametrize("label", ["baseline", "candidate"])
def test_native_seed_supports_fixed_low_without_forcing_one_tenant(label):
    for host in ("temporary", "seed-2"):
        spec = _version(label, host=host).resolved_spec
        experiment._check_reviewed_version(label, spec, STABLE)
        spec["model"]["capabilities"]["reasoning_modes"] = ["low"]
        experiment._check_reviewed_version(label, spec, STABLE)


@pytest.mark.parametrize("label", ["baseline", "candidate"])
@pytest.mark.parametrize(
    "path,value",
    [
        ("model", "deepseek-v4.1-flash-1017"),
        ("provider", "deepseek"),
        ("provider_egress", None),
        ("provider_egress.policy_version", "legacy"),
        ("provider_egress.base_url", None),
        ("provider_egress.base_url", ROUTE.replace("beijing", "hangzhou")),
        ("provider_egress.base_url", ROUTE.replace("aliyuncs.com", "aliyuncs.com.invalid")),
        ("provider_egress.base_url", ROUTE.replace("/v1", "/v2")),
        ("provider_egress.base_url", ROUTE + "?proxy=1"),
        ("capabilities.reasoning_mode", "auto"),
        ("capabilities.reasoning_modes", "low"),
        ("capabilities.reasoning_modes", ["low", "low"]),
        ("capabilities.reasoning_effort", "high"),
        ("reasoning_effort", "high"),
        ("model_version", "unreviewed"),
        ("retry_policy.max_attempts", 2),
        ("retry_policy.upgrade_on_retry", True),
        ("fallback_chain", ["other"]),
        ("fallback_profiles", [{}]),
    ],
)
def test_stable_rejects_drift_before_publication(label, path, value):
    spec = _version(label).resolved_spec
    target = spec["model"]
    *parents, key = path.split(".")
    for field in parents:
        target = target[field]
    target[key] = value
    with pytest.raises(ValueError, match="does not match") as error:
        experiment._check_reviewed_version(label, spec, STABLE)
    assert "temporary" not in str(error.value)


def test_context_catalog_must_identify_the_same_model():
    spec = _version("candidate").resolved_spec
    model = spec["model"]
    metadata = {
        "schema_version": 1,
        "deployment_id": "fixture",
        "source_version": "v1",
        "resolved_model": model["model"],
    }
    model["capabilities"]["context_metadata"] = metadata
    experiment._check_reviewed_version("candidate", spec, STABLE)
    metadata["resolved_model"] = "deepseek-v4.1-flash-1017"
    with pytest.raises(ValueError):
        experiment._check_reviewed_version("candidate", spec, STABLE)


def test_retry_cannot_silently_raise_wire_effort(monkeypatch):
    resolve = experiment.resolve_options

    def upgraded(profile, route, request, *, stream):
        options = resolve(profile, route, request, stream=stream)
        if request.preserve_high_effort:
            return {**options, "reasoning_effort": "high"}
        return options

    monkeypatch.setattr(experiment, "resolve_options", upgraded)
    with pytest.raises(ValueError, match="does not match"):
        experiment._check_reviewed_version("baseline", _version("baseline").resolved_spec, STABLE)


@pytest.mark.parametrize("method", [REVIEWED, EFFICIENT])
def test_historical_methods_do_not_require_frozen_egress(method):
    config = method_config(method)
    for label in ("baseline", "candidate"):
        spec = _version(label).resolved_spec
        del spec["model"]["provider_egress"]
        spec["prompt"]["system_prompt"] = config["prompts"][label]
        spec["model"]["capabilities"]["reasoning_mode"] = config["modes"][label]
        experiment._check_reviewed_version(label, spec, method)


class _BeforeDataset(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "endpoint", "deployment"])
async def test_same_region_is_not_enough_for_a_paired_run(monkeypatch, change):
    context = SimpleNamespace(
        workspace_id=str(WORKSPACE),
        organization=SimpleNamespace(principal=object(), organization_id="fixture"),
        permissions={"evaluation_manage", "evaluation_run"},
        model_copy=lambda **kwargs: context,
    )
    conn = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"),
        get_isolation_level=AsyncMock(return_value="READ COMMITTED"),
        begin_nested=nullcontext,
    )
    db = SimpleNamespace(
        sync_session=None, flush=AsyncMock(), connection=AsyncMock(return_value=conn)
    )
    versions = [
        _version("baseline"),
        _version("candidate", host="other" if change == "endpoint" else "temporary"),
    ]
    if change == "deployment":
        for i, version in enumerate(versions):
            model = version.resolved_spec["model"]
            model["capabilities"]["context_metadata"] = {
                "schema_version": 1,
                "deployment_id": f"deployment-{i}",
                "source_version": "v1",
                "resolved_model": model["model"],
            }
            version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    work = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock(side_effect=versions))
    monkeypatch.setattr(experiment, "AsyncSession", lambda **kw: nullcontext(work))
    monkeypatch.setattr(experiment, "workspace_scope", lambda _: nullcontext())
    monkeypatch.setattr(
        experiment.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=context)),
    )
    monkeypatch.setattr(experiment, "_items", lambda *args, **kwargs: [])
    monkeypatch.setattr(experiment, "_check_overlap", AsyncMock())
    boundary = Mock(side_effect=_BeforeDataset)
    monkeypatch.setattr(experiment, "EvaluationDatasetService", boundary)
    with pytest.raises(_BeforeDataset if change == "none" else ValueError):
        await experiment.create_run(
            db,
            context,
            [{"reviewed_split": "DEV", "reviewed_version": STABLE}],
            baseline_version_id=UUID(int=105),
            candidate_version_id=UUID(int=106),
            pricing_snapshot_id=UUID(int=107),
            method_hash="a" * 64,
            split="DEV",
        )
    assert work.scalar.await_count == 2
    assert boundary.call_count == int(change == "none")
