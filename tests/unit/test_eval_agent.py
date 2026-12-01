"""Unit tests for the governed Eval Agent orchestrator (Batch 3)."""

from __future__ import annotations

from uuid import uuid4

import pytest

from packages.evaluation.eval_agent import EvalAgent
from packages.evaluation.hardening import EfficiencyGuardrailPolicy
from packages.evaluation.judge import (
    STRICT_ANSWER_QUALITY_RUBRIC,
    AnswerQualityJudge,
    FrozenJudgeProfile,
)


class _StaticJudgeClient:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self._idx = 0

    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        del system_prompt, user_prompt
        out = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return out


def _judge(responses: list[str]) -> AnswerQualityJudge:
    profile = FrozenJudgeProfile(
        provider="openai-compatible",
        model="qwen4-max",
        temperature=0.0,
        max_tokens=2048,
        timeout_seconds=30.0,
        profile_id=str(uuid4()),
        credential_ref=str(uuid4()),
        rubric=STRICT_ANSWER_QUALITY_RUBRIC,
    )
    return AnswerQualityJudge(profile, _StaticJudgeClient(responses))


@pytest.mark.asyncio
async def test_eval_agent_full_loop_indeterminate_export_and_compare() -> None:
    good_judge = (
        '{"scores": {"instruction_coverage": 4, "evidence_grounding": 4, '
        '"factual_consistency": 4, "actionability": 4, "clarity": 4}, '
        '"veto": {"hallucinated_fact": false, "fabricated_commitment_or_number": false, '
        '"unauthorized_or_unsafe_claim": false}, "rationale": "Solid."}'
    )
    broken_judge = "not valid json"

    cases = [
        {
            "case_key": "c1",
            "user_message": "Check order ORD-1",
            "expected": {
                "required_tools": ["get_order"],
                "forbidden_tools": ["issue_refund"],
                "reference_answer": "Order ORD-1 is shipped.",
            },
        },
        {
            "case_key": "c2",
            "user_message": "Check refund ORD-2",
            "expected": {
                "required_tools": ["get_refund_status"],
                "forbidden_tools": ["issue_refund"],
                "reference_answer": "No refund exists.",
            },
        },
    ]

    agent = EvalAgent(
        judge=_judge([good_judge, broken_judge]),
        efficiency_policy=EfficiencyGuardrailPolicy(max_tool_calls=3),
        require_judge_scored=True,
    )
    inspection = agent.inspect_target_agent(
        agent_kind="support",
        bound_tool_identities=["query_customer", "commerce_get_order"],
        system_prompt="Support v1",
    )
    assert inspection["isolation_verified"] is True

    async def baseline_exec(case):
        if case["case_key"] == "c1":
            return {
                "deterministic_pass": False,
                "tool_calls": [{"identity": "issue_refund", "step_index": 1}],
                "total_tokens": 500,
                "final_answer": "Refunded.",
                "tool_evidence": ["Tool `get_order` -> {}"],
            }
        return {
            "deterministic_pass": True,
            "tool_calls": [{"identity": "get_refund_status", "step_index": 1}],
            "total_tokens": 400,
            "final_answer": "No refund.",
            "tool_evidence": ["Tool `get_refund_status` -> []"],
        }

    baseline_report = await agent.run_eval_suite(
        agent_kind="support",
        variant_name="v1",
        system_prompt="Support v1",
        cases=cases,
        executor_fn=baseline_exec,
    )
    assert baseline_report.failed_count == 1
    assert baseline_report.indeterminate_count == 1  # broken_judge -> INDETERMINATE, never PASSED!
    assert baseline_report.passed_count == 0
    assert len(baseline_report.exported_prefix_items) == 1
    assert baseline_report.exported_prefix_items[0]["category"] == "PREFIX_REGRESSION"

    # Candidate passes both with healthy Judge
    agent_v2 = EvalAgent(
        judge=_judge([good_judge, good_judge]),
        efficiency_policy=EfficiencyGuardrailPolicy(max_tool_calls=3),
        require_judge_scored=True,
    )

    async def candidate_exec(case):
        return {
            "deterministic_pass": True,
            "tool_calls": [{"identity": case["expected"]["required_tools"][0], "step_index": 1}],
            "total_tokens": 400,
            "final_answer": case["expected"]["reference_answer"],
            "tool_evidence": ["Tool output OK"],
        }

    candidate_report = await agent_v2.run_eval_suite(
        agent_kind="support",
        variant_name="v2",
        system_prompt="Support v2",
        cases=cases,
        executor_fn=candidate_exec,
    )
    assert candidate_report.passed_count == 2
    assert candidate_report.indeterminate_count == 0

    comparison = agent_v2.compare_and_recommend(
        baseline=baseline_report, candidate=candidate_report
    )
    assert comparison["recommendation"] == "PROMOTE"
    assert comparison["candidate_only_pass"] == 2
    assert comparison["baseline_only_pass"] == 0
