"""Gateway-backed evaluation model discovery and role configuration (E2).

Reads available ModelProfiles and ProviderCredentials from the workspace's
ModelGateway repository without ever exposing secrets. Supports per-role
overrides (judge, user_simulator, failure_attributor) while defaulting to the
workspace's enabled Aliyun DashScope DeepSeek model when present.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any
from uuid import UUID

from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelRequest,
    ResolvedModelExecutionPlan,
)
from packages.model_gateway.errors import EmptyModelResponseError
from packages.model_gateway.models import ModelProfile, ProviderCredential


class EvaluationModelRole(StrEnum):
    JUDGE = "judge"
    USER_SIMULATOR = "user_simulator"
    FAILURE_ATTRIBUTOR = "failure_attributor"


class EvaluationTaskKind(StrEnum):
    """Distinct evaluation task types that require different thinking & token budgets."""

    JUDGE_SCORING = "judge_scoring"
    FAILURE_ATTRIBUTION = "failure_attribution"
    PREFIX_REGRESSION = "prefix_regression"
    USER_SIMULATOR = "user_simulator"
    KV_CACHE_BENCHMARK = "kv_cache_benchmark"


@dataclass(frozen=True, slots=True)
class EvaluationTaskPolicy:
    """Per-task thinking mode and minimum max_tokens floor.

    Reasoning tasks (judge, semantic attribution, prefix boundary decisions) keep
    thinking enabled with a generous ``min_max_tokens`` floor so reasoning tokens
    never starve the structured output.  High-frequency / mechanical tasks
    (user simulator turns, KV cache probes) default to ``NON_THINKING`` with a
    compact token budget.
    """

    task_kind: EvaluationTaskKind
    request_mode: AliyunDeepSeekRequestMode
    min_max_tokens: int
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_kind": self.task_kind.value,
            "request_mode": self.request_mode.value,
            "thinking_enabled": self.request_mode == AliyunDeepSeekRequestMode.PROVIDER_DEFAULT,
            "min_max_tokens": self.min_max_tokens,
            "rationale": self.rationale,
        }


DEFAULT_EVALUATION_TASK_POLICIES: dict[EvaluationTaskKind, EvaluationTaskPolicy] = {
    EvaluationTaskKind.JUDGE_SCORING: EvaluationTaskPolicy(
        task_kind=EvaluationTaskKind.JUDGE_SCORING,
        request_mode=AliyunDeepSeekRequestMode.PROVIDER_DEFAULT,
        min_max_tokens=2048,
        rationale=(
            "Nuanced rubric & Veto checks benefit from reasoning; 2048 floor prevents empty JSON."
        ),
    ),
    EvaluationTaskKind.FAILURE_ATTRIBUTION: EvaluationTaskPolicy(
        task_kind=EvaluationTaskKind.FAILURE_ATTRIBUTION,
        request_mode=AliyunDeepSeekRequestMode.PROVIDER_DEFAULT,
        min_max_tokens=3072,
        rationale=(
            "Multi-step silent-failure root-cause tracing needs deep reasoning and larger headroom."
        ),
    ),
    EvaluationTaskKind.PREFIX_REGRESSION: EvaluationTaskPolicy(
        task_kind=EvaluationTaskKind.PREFIX_REGRESSION,
        request_mode=AliyunDeepSeekRequestMode.PROVIDER_DEFAULT,
        min_max_tokens=1536,
        rationale=(
            "Policy/memory boundary decisions benefit from reasoning; 1536 covers thinking + JSON."
        ),
    ),
    EvaluationTaskKind.USER_SIMULATOR: EvaluationTaskPolicy(
        task_kind=EvaluationTaskKind.USER_SIMULATOR,
        request_mode=AliyunDeepSeekRequestMode.NON_THINKING,
        min_max_tokens=768,
        rationale=(
            "Interactive user turns only need grounded tool/reply dispatch; non-thinking is faster."
        ),
    ),
    EvaluationTaskKind.KV_CACHE_BENCHMARK: EvaluationTaskPolicy(
        task_kind=EvaluationTaskKind.KV_CACHE_BENCHMARK,
        request_mode=AliyunDeepSeekRequestMode.NON_THINKING,
        min_max_tokens=512,
        rationale=(
            "Prefix-cache benchmarks isolate input caching without reasoning-length variance."
        ),
    ),
}


def resolve_task_policy(
    task_kind: EvaluationTaskKind,
    *,
    override_request_mode: AliyunDeepSeekRequestMode | None = None,
    override_min_max_tokens: int | None = None,
) -> EvaluationTaskPolicy:
    base = DEFAULT_EVALUATION_TASK_POLICIES[task_kind]
    return EvaluationTaskPolicy(
        task_kind=task_kind,
        request_mode=override_request_mode or base.request_mode,
        min_max_tokens=(
            override_min_max_tokens
            if override_min_max_tokens is not None and override_min_max_tokens > 0
            else base.min_max_tokens
        ),
        rationale=base.rationale,
    )


def apply_task_policy(
    plan: ResolvedModelExecutionPlan,
    policy: EvaluationTaskPolicy,
) -> tuple[ResolvedModelExecutionPlan, AliyunDeepSeekRequestMode]:
    """Ensure the execution plan has at least ``policy.min_max_tokens`` and return request_mode."""

    adjusted_primary = (
        replace(plan.primary, max_tokens=policy.min_max_tokens)
        if plan.primary.max_tokens < policy.min_max_tokens
        else plan.primary
    )
    adjusted_fallbacks = tuple(
        replace(fb, max_tokens=policy.min_max_tokens)
        if fb.max_tokens < policy.min_max_tokens
        else fb
        for fb in plan.fallbacks
    )
    adjusted_plan = replace(plan, primary=adjusted_primary, fallbacks=adjusted_fallbacks)
    return adjusted_plan, policy.request_mode


@dataclass(frozen=True, slots=True)
class GatewayModelCandidate:
    """Non-secret projection of one enabled gateway model profile."""

    profile_id: str
    name: str
    provider: str
    model: str
    base_url: str | None
    temperature: float
    max_tokens: int
    timeout_seconds: float
    enabled: bool
    is_aliyun_deepseek: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "timeout_seconds": self.timeout_seconds,
            "enabled": self.enabled,
            "is_aliyun_deepseek": self.is_aliyun_deepseek,
        }


def _is_aliyun_deepseek(*, base_url: str | None, model: str) -> bool:
    url = (base_url or "").lower()
    model_lower = (model or "").lower()
    return "deepseek" in model_lower and ("dashscope.aliyuncs.com" in url or not url)


def select_default_candidate(
    candidates: Sequence[GatewayModelCandidate],
) -> GatewayModelCandidate | None:
    enabled = [c for c in candidates if c.enabled]
    if not enabled:
        return None
    for candidate in enabled:
        if candidate.is_aliyun_deepseek:
            return candidate
    for candidate in enabled:
        if "deepseek" in candidate.model.lower():
            return candidate
    return enabled[0]


class EvaluationModelConfigService:
    """Resolve available gateway models and role-specific overrides for evaluation."""

    def __init__(self, gateway_repository: Any) -> None:
        self.gateway_repository = gateway_repository

    async def list_gateway_models(
        self,
        context: WorkspaceExecutionContext,
    ) -> list[GatewayModelCandidate]:
        profiles: Sequence[ModelProfile] = await self.gateway_repository.list_model_profiles(
            context
        )
        candidates: list[GatewayModelCandidate] = []
        for profile in profiles:
            credential: (
                ProviderCredential | None
            ) = await self.gateway_repository.get_provider_credential(
                context, profile.provider_credential_id
            )
            if credential is None or not credential.enabled:
                continue
            candidates.append(
                GatewayModelCandidate(
                    profile_id=str(profile.id),
                    name=str(profile.name),
                    provider=str(credential.provider),
                    model=str(profile.model),
                    base_url=credential.base_url,
                    temperature=float(profile.temperature),
                    max_tokens=int(profile.max_tokens),
                    timeout_seconds=float(profile.timeout_seconds),
                    enabled=bool(profile.enabled),
                    is_aliyun_deepseek=_is_aliyun_deepseek(
                        base_url=credential.base_url, model=str(profile.model)
                    ),
                )
            )
        candidates.sort(
            key=lambda c: (not c.is_aliyun_deepseek, not c.enabled, c.name, c.profile_id)
        )
        return candidates

    async def resolve_role_models(
        self,
        context: WorkspaceExecutionContext,
        *,
        overrides: Mapping[str, UUID | str | None] | None = None,
    ) -> dict[str, Any]:
        candidates = await self.list_gateway_models(context)
        by_id = {c.profile_id: c for c in candidates if c.enabled}
        default_candidate = select_default_candidate(candidates)
        override_map = overrides or {}
        resolved: dict[str, dict[str, Any] | None] = {}
        for role in EvaluationModelRole:
            override_id = override_map.get(role.value)
            if override_id is not None:
                key = str(override_id)
                if key not in by_id:
                    raise AgentHubError(
                        "EVALUATION_MODEL_PROFILE_UNAVAILABLE",
                        f"Configured evaluation model for {role.value} is unavailable.",
                        422,
                    )
                resolved[role.value] = {
                    **by_id[key].to_dict(),
                    "resolution_source": "override",
                }
            elif default_candidate is not None:
                resolved[role.value] = {
                    **default_candidate.to_dict(),
                    "resolution_source": "gateway_default",
                }
            else:
                resolved[role.value] = None
        return {
            "available_models": [c.to_dict() for c in candidates],
            "default_profile_id": default_candidate.profile_id if default_candidate else None,
            "roles": resolved,
            "task_policies": {
                kind.value: policy.to_dict()
                for kind, policy in DEFAULT_EVALUATION_TASK_POLICIES.items()
            },
        }


async def generate_with_non_thinking_fallback(
    gateway: Any,
    ctx: WorkspaceExecutionContext,
    plan: ResolvedModelExecutionPlan,
    request: ModelRequest,
) -> Any:
    """Transparently retry once in NON_THINKING mode if thinking exhausts output tokens."""

    try:
        return await gateway.generate_resolved(ctx, plan, request)
    except EmptyModelResponseError:
        if request.request_mode == AliyunDeepSeekRequestMode.NON_THINKING:
            raise
        fallback_req = replace(
            request,
            request_mode=AliyunDeepSeekRequestMode.NON_THINKING,
        )
        return await gateway.generate_resolved(ctx, plan, fallback_req)


__all__ = [
    "DEFAULT_EVALUATION_TASK_POLICIES",
    "EvaluationModelConfigService",
    "EvaluationModelRole",
    "EvaluationTaskKind",
    "EvaluationTaskPolicy",
    "GatewayModelCandidate",
    "apply_task_policy",
    "generate_with_non_thinking_fallback",
    "resolve_task_policy",
    "select_default_candidate",
]
