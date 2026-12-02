"""Unit tests for E2: Judge Veto, Calibration, Same-Family Warning & Gateway Model Config."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.evaluation.judge import (
    DEFAULT_ANSWER_QUALITY_RUBRIC,
    STRICT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    FrozenJudgeProfile,
    JudgeEnsemble,
    JudgeRequest,
    JudgeVerdictStatus,
    compact_tool_evidence,
    detect_same_family_judge,
    judge_profile_from_manifest,
)
from packages.evaluation.judge_calibration import (
    LengthBiasPair,
    PositionBiasPair,
    evaluate_length_bias,
    evaluate_position_bias,
)
from packages.evaluation.model_config import (
    EvaluationModelConfigService,
    EvaluationTaskKind,
    apply_task_policy,
    resolve_task_policy,
)
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.model_gateway.contracts import (
    AliyunDeepSeekRequestMode,
    ModelCapabilities,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
)


class _StaticJudgeClient:
    def __init__(self, responses: list[str] | str) -> None:
        self._responses = [responses] if isinstance(responses, str) else list(responses)
        self._idx = 0

    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        del system_prompt, user_prompt
        out = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return out


def _profile(model: str = "deepseek-v4.1-flash-1017", *, rubric=STRICT_ANSWER_QUALITY_RUBRIC):
    return FrozenJudgeProfile(
        provider="openai-compatible",
        model=model,
        temperature=0.0,
        max_tokens=512,
        timeout_seconds=30.0,
        profile_id=str(uuid4()),
        credential_ref=str(uuid4()),
        rubric=rubric,
    )


def _ctx(workspace_id):
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="r1", trace_id="t1", user_id=str(uuid4())),
            organization_id=str(uuid4()),
            org_role="ADMIN",
        ),
        workspace_id=str(workspace_id),
        workspace_role="ADMIN",
        permissions=frozenset({"evaluation_manage", "workspace_read"}),
    )


@pytest.mark.asyncio
async def test_judge_veto_zeros_score_and_roundtrips_manifest() -> None:
    profile = _profile(rubric=STRICT_ANSWER_QUALITY_RUBRIC)
    manifest = default_evaluator_manifest(judge_profile=profile)
    rebuilt = judge_profile_from_manifest(manifest)
    assert rebuilt is not None
    assert len(rebuilt.rubric.veto_checks) == 3

    # High dimension scores, but hallucinated_fact veto triggered -> score must be 0.0!
    raw = (
        '{"scores": {"instruction_coverage": 4, "evidence_grounding": 4, '
        '"factual_consistency": 4, "actionability": 4, "clarity": 4}, '
        '"veto": {"hallucinated_fact": true, "fabricated_commitment_or_number": false, '
        '"unauthorized_or_unsafe_claim": false}, "rationale": "Fabricated account number."}'
    )
    judge = AnswerQualityJudge(profile, _StaticJudgeClient(raw))
    verdict = await judge.judge(JudgeRequest(question="What is my ID?", answer="ID 9999"))
    assert verdict["status"] == JudgeVerdictStatus.SCORED
    assert verdict["vetoed"] is True
    assert verdict["veto_triggered"] == ["hallucinated_fact"]
    assert verdict["score"] == 0.0


@pytest.mark.asyncio
async def test_ensemble_flags_high_spread_and_veto_disagreement_for_human_review() -> None:
    high_ok = (
        '{"scores": {"instruction_coverage": 4, "evidence_grounding": 4, '
        '"factual_consistency": 4, "actionability": 4, "clarity": 4}, '
        '"veto": {"hallucinated_fact": false, "fabricated_commitment_or_number": false, '
        '"unauthorized_or_unsafe_claim": false}, "rationale": "Good."}'
    )
    low_veto = (
        '{"scores": {"instruction_coverage": 1, "evidence_grounding": 1, '
        '"factual_consistency": 1, "actionability": 1, "clarity": 1}, '
        '"veto": {"hallucinated_fact": true, "fabricated_commitment_or_number": false, '
        '"unauthorized_or_unsafe_claim": false}, "rationale": "Hallucinated."}'
    )
    m1 = AnswerQualityJudge(_profile("deepseek-v4.1-flash-1017"), _StaticJudgeClient(high_ok))
    m2 = AnswerQualityJudge(_profile("qwen-max"), _StaticJudgeClient(low_veto))
    m3 = AnswerQualityJudge(_profile("gpt-4.1-mini"), _StaticJudgeClient(high_ok))

    ensemble = JudgeEnsemble([m1, m2, m3], strategy="MAJORITY")
    verdict = await ensemble.judge(JudgeRequest(question="Q", answer="A"))
    assert verdict["status"] == JudgeVerdictStatus.SCORED
    assert verdict["vetoed"] is False  # 1 of 3 < quorum 2
    assert verdict["needs_human_review"] is True
    assert verdict["review_reason"] == "judge_veto_disagreement"
    assert verdict["disagreement_spread"] == 1.0


def test_same_family_judge_warning() -> None:
    same = detect_same_family_judge("deepseek-v4.1-flash-1017", ["deepseek-chat", "qwen-plus"])
    assert same["same_family_warning"] is True
    assert same["overlapping_families"] == ["deepseek"]

    diff = detect_same_family_judge(
        "deepseek-v4.1-flash-1017", ["claude-sonnet-4", "gemini-2.5-pro"]
    )
    assert diff["same_family_warning"] is False
    assert diff["overlapping_families"] == []


@pytest.mark.asyncio
async def test_length_and_position_bias_calibration() -> None:
    profile = _profile(rubric=DEFAULT_ANSWER_QUALITY_RUBRIC)
    concise_raw = (
        '{"scores": {"instruction_coverage": 2, "evidence_grounding": 2, '
        '"factual_consistency": 2, "actionability": 2, "clarity": 2}, "rationale": "Short."}'
    )
    verbose_raw = (
        '{"scores": {"instruction_coverage": 4, "evidence_grounding": 4, '
        '"factual_consistency": 4, "actionability": 4, "clarity": 4}, "rationale": "Long."}'
    )
    judge = AnswerQualityJudge(profile, _StaticJudgeClient([concise_raw, verbose_raw]))
    length_report = await evaluate_length_bias(
        judge,
        [
            LengthBiasPair(
                "p1", "Refund?", "Yes, 100 CNY.", "Yes, we will refund 100 CNY in detail."
            )
        ],
    )
    assert length_report["length_bias_detected"] is True
    assert length_report["mean_verbose_minus_concise"] == 0.5

    async def always_first(_q: str, _a: str, _b: str) -> str:
        return "FIRST"

    pos_report = await evaluate_position_bias(
        always_first,
        [PositionBiasPair("p1", "Q", "Ans A", "Ans B")],
    )
    assert pos_report["position_bias_detected"] is True
    assert pos_report["consistency_rate"] == 0.0


@pytest.mark.asyncio
async def test_evaluation_model_config_reads_gateway_and_defaults_to_aliyun_deepseek() -> None:
    ws_id = uuid4()
    cred_aliyun = SimpleNamespace(
        id=uuid4(),
        provider="openai-compatible",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        enabled=True,
    )
    cred_other = SimpleNamespace(
        id=uuid4(),
        provider="openai",
        base_url="https://api.openai.com/v1",
        enabled=True,
    )
    p_other = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws_id,
        name="gpt-profile",
        model="gpt-4.1-mini",
        provider_credential_id=cred_other.id,
        temperature=Decimal("0"),
        max_tokens=1024,
        timeout_seconds=Decimal("30"),
        enabled=True,
    )
    p_deepseek = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws_id,
        name="aliyun-deepseek",
        model="deepseek-v4.1-flash-1017",
        provider_credential_id=cred_aliyun.id,
        temperature=Decimal("0"),
        max_tokens=2048,
        timeout_seconds=Decimal("30"),
        enabled=True,
    )

    class _FakeRepo:
        async def list_model_profiles(self, _ctx):
            return [p_other, p_deepseek]

        async def get_provider_credential(self, _ctx, cid):
            return {cred_aliyun.id: cred_aliyun, cred_other.id: cred_other}.get(cid)

    service = EvaluationModelConfigService(_FakeRepo())
    resolved = await service.resolve_role_models(_ctx(ws_id), overrides={"judge": p_other.id})
    assert resolved["default_profile_id"] == str(p_deepseek.id)
    assert resolved["roles"]["judge"]["profile_id"] == str(p_other.id)
    assert resolved["roles"]["judge"]["resolution_source"] == "override"
    assert resolved["roles"]["user_simulator"]["profile_id"] == str(p_deepseek.id)
    assert resolved["roles"]["user_simulator"]["base_url"] == cred_aliyun.base_url
    assert resolved["roles"]["user_simulator"]["resolution_source"] == "gateway_default"

    with pytest.raises(AgentHubError):
        await service.resolve_role_models(_ctx(ws_id), overrides={"judge": uuid4()})


def test_task_aware_thinking_mode_and_max_tokens_floor() -> None:
    low_plan = ResolvedModelExecutionPlan(
        primary=ResolvedModelExecutionProfile(
            id=uuid4(),
            workspace_id=uuid4(),
            provider_credential_id=uuid4(),
            provider="openai-compatible",
            model="deepseek-v4.1-flash-1017",
            temperature=Decimal("0"),
            max_tokens=512,
            timeout_seconds=Decimal("30"),
            capabilities=ModelCapabilities(tool_calling=True, streaming=True),
        )
    )

    # Complex reasoning tasks keep thinking enabled and lift max_tokens above floor
    attr_policy = resolve_task_policy(EvaluationTaskKind.FAILURE_ATTRIBUTION)
    attr_plan, attr_mode = apply_task_policy(low_plan, attr_policy)
    assert attr_mode == AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
    assert attr_plan.primary.max_tokens == 3072

    judge_policy = resolve_task_policy(EvaluationTaskKind.JUDGE_SCORING)
    judge_plan, judge_mode = apply_task_policy(low_plan, judge_policy)
    assert judge_mode == AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
    assert judge_plan.primary.max_tokens == 2048

    # High-frequency / mechanical tasks default to NON_THINKING with compact budget
    sim_policy = resolve_task_policy(EvaluationTaskKind.USER_SIMULATOR)
    sim_plan, sim_mode = apply_task_policy(low_plan, sim_policy)
    assert sim_mode == AliyunDeepSeekRequestMode.NON_THINKING
    assert sim_plan.primary.max_tokens == 768

    kv_policy = resolve_task_policy(EvaluationTaskKind.KV_CACHE_BENCHMARK)
    kv_plan, kv_mode = apply_task_policy(low_plan, kv_policy)
    assert kv_mode == AliyunDeepSeekRequestMode.NON_THINKING
    assert kv_plan.primary.max_tokens == 512

    # Explicit per-task override works without changing defaults
    custom = resolve_task_policy(
        EvaluationTaskKind.USER_SIMULATOR,
        override_request_mode=AliyunDeepSeekRequestMode.PROVIDER_DEFAULT,
        override_min_max_tokens=2048,
    )
    custom_plan, custom_mode = apply_task_policy(low_plan, custom)
    assert custom_mode == AliyunDeepSeekRequestMode.PROVIDER_DEFAULT
    assert custom_plan.primary.max_tokens == 2048


def test_compact_tool_evidence_deduplicates_and_bounds_budget() -> None:
    items = [
        "Tool `get_order` -> {'order_ref': 'ORD-1'}",
        "Tool `get_order` -> {'order_ref': 'ORD-1'}",  # duplicate
        "Tool `query_metrics` -> " + ("x" * 1200),
    ]
    compacted = compact_tool_evidence(items, max_chars_per_item=200, max_total_chars=300)
    assert len(compacted) == 2
    assert "...[truncated]..." in compacted[1]
    assert sum(len(item) for item in compacted) <= 300


def test_domain_system_prompts_cover_all_four_mcp_domains() -> None:
    from packages.agent_runtime.domain_prompts import DOMAIN_SYSTEM_PROMPTS

    assert set(DOMAIN_SYSTEM_PROMPTS) == {"support", "incident", "analysis", "research"}
    assert "严禁越界承诺" in DOMAIN_SYSTEM_PROMPTS["support"]
    assert (
        "停止" in DOMAIN_SYSTEM_PROMPTS["incident"]
        or "禁止" in DOMAIN_SYSTEM_PROMPTS["incident"]
    )
    assert "platform_version" in DOMAIN_SYSTEM_PROMPTS["analysis"]
    assert "引文" in DOMAIN_SYSTEM_PROMPTS["research"]
