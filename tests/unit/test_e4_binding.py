"""Offline REVIEWED publication binding tests. No paper, database or provider."""

from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from packages.agent_runtime.publish import _model_snapshot
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.contracts import (
    PROVIDER_EGRESS_POLICY_VERSION,
    ModelCapabilities,
    ProviderEgress,
)
from packages.model_gateway.profile_resolution import ResolvedModelProfile
from scripts import eval4_experiment as experiment
from scripts.eval4_runtime import POLICY_PROMPTS

WORKSPACE = UUID(int=1)
BASE = UUID(int=2)
CANDIDATE = UUID(int=3)


def _version(label):
    profile = ResolvedModelProfile(
        id=UUID(int=4 if label == "baseline" else 5),
        workspace_id=WORKSPACE,
        provider_credential_id=UUID(int=6),
        model="deepseek-v4.1-flash-1214",
        temperature=Decimal("0.1"),
        max_tokens=3072,
        timeout_seconds=Decimal("90"),
        fallback_profile_id=None,
        capabilities=ModelCapabilities(
            gateway_adapter="native",
            streaming=True,
            max_context_tokens=32768,
            reasoning_mode="off" if label == "baseline" else "low",
            reasoning_modes=("off", "low"),
        ),
    )
    route = ProviderEgress(
        policy_version=PROVIDER_EGRESS_POLICY_VERSION,
        base_url="https://synthetic.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
    )
    spec = {
        "spec_schema_version": 2,
        "prompt": {"system_prompt": POLICY_PROMPTS[label], "prompt_version": 1},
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


@pytest.mark.parametrize("label", ["baseline", "candidate"])
@pytest.mark.parametrize(
    "path,value",
    [
        ("prompt.system_prompt", "unrelated"),
        ("model.model", "another-model"),
        ("model.max_tokens", 512),
        ("model.max_tokens", 3072.0),
        ("model.temperature", 0.10001),
        ("model.temperature", "0.1"),
        ("model.capabilities.reasoning_mode", "auto"),
        ("model.capabilities.reasoning_modes", []),
        ("model.retry_policy.max_attempts", 2),
        ("model.retry_policy.max_attempts", True),
        ("model.fallback_chain", ["other"]),
        ("model.fallback_profiles", [{}]),
        ("tools", [{}]),
        ("runtime.working_state_enabled", True),
        ("runtime.tool_output_offload", {"enabled": True}),
        ("runtime.subagents", {"enabled": True}),
        ("runtime.research_subagents", {"enabled": True}),
        ("runtime.memory", {"thread_history_search": True}),
        ("retrieval.knowledge_bindings", [{}]),
        ("wiki_binding", {"enabled": True}),
    ],
)
def test_wrong_setting(label, path, value):
    spec = _version(label).resolved_spec
    parts = path.split(".")
    target = spec
    for name in parts[:-1]:
        target = target[name]
    target[parts[-1]] = value
    with pytest.raises(ValueError, match=f"Reviewed {label} AgentVersion"):
        experiment._check_reviewed_version(label, spec)


@pytest.mark.parametrize("label,other", [("baseline", "candidate"), ("candidate", "baseline")])
def test_swapping_only_mode_or_only_prompt_is_rejected(label, other):
    for field in ("model", "prompt"):
        spec = _version(label).resolved_spec
        spec[field] = _version(other).resolved_spec[field]
        with pytest.raises(ValueError, match="AgentVersion"):
            experiment._check_reviewed_version(label, spec)


class _DatasetBoundary(Exception):
    """Stop at the first publication step, before any persistence."""


@pytest.mark.asyncio
@pytest.mark.parametrize("split", ["DEV", "HOLDOUT"])
@pytest.mark.parametrize("scenario", ["valid", "baseline", "candidate", "tampered", "legacy"])
async def test_create_preflight(monkeypatch, split, scenario):
    context = SimpleNamespace(
        workspace_id=str(WORKSPACE),
        organization=SimpleNamespace(principal=object(), organization_id="synthetic"),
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
    versions = [_version("baseline"), _version("candidate")]
    if scenario in ("baseline", "candidate"):
        versions[int(scenario == "candidate")] = _version(
            "candidate" if scenario == "baseline" else "baseline"
        )
    if scenario == "tampered":
        versions[1].resolved_spec_hash = "0" * 64
    work = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock(side_effect=versions))
    monkeypatch.setattr(experiment, "AsyncSession", lambda **kwargs: nullcontext(work))
    monkeypatch.setattr(experiment, "workspace_scope", lambda _: nullcontext())
    monkeypatch.setattr(
        experiment.TenantService,
        "get_workspace_access",
        AsyncMock(return_value=SimpleNamespace(context=context)),
    )
    # Row validation is independent. No real task or answer enters this test.
    monkeypatch.setattr(experiment, "_items", lambda *args, **kwargs: [])
    monkeypatch.setattr(experiment, "_check_overlap", AsyncMock())
    boundary = Mock(side_effect=_DatasetBoundary)
    monkeypatch.setattr(experiment, "EvaluationDatasetService", boundary)
    error = {
        "valid": _DatasetBoundary,
        "legacy": _DatasetBoundary,
        "tampered": AgentHubError,
    }.get(scenario, ValueError)
    with pytest.raises(error):
        await experiment.create_run(
            db,
            context,
            [{}] if scenario == "legacy" else [{"reviewed_split": split}],
            baseline_version_id=BASE,
            candidate_version_id=CANDIDATE,
            pricing_snapshot_id=UUID(int=7),
            split=split,
            method_hash="a" * 64,
        )
    assert boundary.call_count == int(error is _DatasetBoundary)
    assert work.scalar.await_count == {"legacy": 0, "baseline": 1}.get(scenario, 2)
