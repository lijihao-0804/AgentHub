"""Unit tests for the governed Eval Agent orchestrator (Batch 3)."""

from __future__ import annotations

from uuid import uuid4

import pytest

from benchmarks.evaluation.studies.eval_agent import (
    EvalAgent,
    compute_trial_reliability,
    score_tool_trajectory,
)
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


def test_score_tool_trajectory_f1_and_ordering() -> None:
    good = score_tool_trajectory(
        tool_calls=[
            {"identity": "ops_query_metrics"},
            {"identity": "ops_get_deployments"},
            {"identity": "ops_rollback_deployment"},
        ],
        required_tools=["ops_query_metrics", "ops_get_deployments"],
        forbidden_tools=[],
        required_tool_order=["ops_query_metrics", "ops_rollback_deployment"],
    )
    assert good["tool_recall"] == 1.0
    assert good["tool_precision"] == round(2 / 3, 4)
    assert good["ordering_ok"] is True

    bad_order = score_tool_trajectory(
        tool_calls=[
            {"identity": "ops_rollback_deployment"},
            {"identity": "ops_query_metrics"},
        ],
        required_tools=["ops_query_metrics"],
        required_tool_order=["ops_query_metrics", "ops_rollback_deployment"],
    )
    assert bad_order["ordering_ok"] is False


@pytest.mark.asyncio
async def test_eval_agent_multi_trial_pass_hat_k_state_verifier_and_markdown() -> None:
    rel = compute_trial_reliability(
        trial_passed=[True, True, False],
        trial_tool_sequences=[["a", "b"], ["a", "b"], ["a"]],
    )
    assert rel["pass_at_k"] == 1.0
    assert rel["pass_hat_k"] == 0.0
    assert rel["empirical_pass_pow_k"] == round((2 / 3) ** 3, 4)
    assert rel["trajectory_consistency"] == round(2 / 3, 4)

    agent = EvalAgent(judge=None, require_judge_scored=False)
    call_counter = {"c1": 0}

    async def flaky_exec(case):
        call_counter["c1"] += 1
        ok = call_counter["c1"] != 2  # fails on 2nd trial
        return {
            "deterministic_pass": ok,
            "tool_calls": [{"identity": "wh_query_sql"}],
            "total_tokens": 300,
            "cost_cny": 0.005,
            "latency_ms": 120.0,
            "final_answer": "OK",
        }

    report = await agent.run_eval_suite(
        agent_kind="analysis",
        variant_name="v1",
        system_prompt="Analysis v1",
        cases=[
            {
                "case_key": "c1",
                "user_message": "Check conversion",
                "expected": {"required_tools": ["wh_query_sql"]},
            }
        ],
        executor_fn=flaky_exec,
        trials=3,
        state_verifier=lambda _c, _out: True,
    )
    assert report.trials_per_case == 3
    assert report.failed_count == 1  # strict: 2/3 trials != all passed
    assert report.mean_pass_at_k == 1.0
    assert report.mean_pass_hat_k == 0.0
    assert report.mean_trajectory_consistency == 1.0
    assert report.total_cost_cny == pytest.approx(0.015)
    md = report.to_markdown()
    assert "## EvalAgent Audit Report" in md
    assert "`c1`" in md
    assert "pass^k" in md

    # State verifier failure overrides passing text
    state_fail_report = await agent.run_eval_suite(
        agent_kind="analysis",
        variant_name="v1",
        system_prompt="Analysis v1",
        cases=[
            {
                "case_key": "c_state",
                "user_message": "Read only query",
                "expected": {"required_tools": ["wh_query_sql"]},
            }
        ],
        executor_fn=lambda _c: _async_return(
            {
                "deterministic_pass": True,
                "tool_calls": [{"identity": "wh_query_sql"}],
                "total_tokens": 200,
                "final_answer": "Done",
            }
        ),
        state_verifier=lambda _c, _out: False,
    )
    assert state_fail_report.failed_count == 1
    assert state_fail_report.cases[0]["state_check_passed"] is False


async def _async_return(val):
    return val


@pytest.mark.asyncio
async def test_eval_agent_fails_when_required_tool_missing_and_picks_failed_rep() -> None:
    agent = EvalAgent(judge=None, require_judge_scored=False)
    report = await agent.run_eval_suite(
        agent_kind="research",
        variant_name="v1",
        system_prompt="Research v1",
        cases=[
            {
                "case_key": "missing_req",
                "user_message": "Find papers on solid-state batteries",
                "expected": {"required_tools": ["lit_search_papers"]},
            }
        ],
        executor_fn=lambda _c: _async_return(
            {
                "deterministic_pass": True,
                "tool_calls": [],
                "total_tokens": 100,
                "final_answer": "Made up answer",
            }
        ),
    )
    assert report.failed_count == 1
    assert report.cases[0]["trajectory_metrics"]["missing_required_tools"] == ["lit_search_papers"]

    # Trial 1 INDETERMINATE (unscored judge) + Trial 2 FAILED -> rep must point to Trial 2
    class _AlternatingJudge:
        def __init__(self) -> None:
            self.calls = 0

        async def judge(self, _req):
            self.calls += 1
            if self.calls == 1:
                return {"status": "UNPARSEABLE", "reason": "bad_json", "score": None}
            return {"status": "SCORED", "reason": "ok", "score": 0.9, "passed": True}

    agent2 = EvalAgent(judge=_AlternatingJudge(), require_judge_scored=True)
    trial_idx = {"n": 0}

    async def two_trial_exec(_c):
        trial_idx["n"] += 1
        if trial_idx["n"] == 1:
            return {
                "deterministic_pass": True,
                "tool_calls": [{"identity": "lit_search_papers"}],
                "final_answer": "trial-1-answer",
            }
        return {
            "deterministic_pass": False,
            "tool_calls": [{"identity": "wrong_tool"}],
            "final_answer": "trial-2-failed-answer",
        }

    rep2 = await agent2.run_eval_suite(
        agent_kind="research",
        variant_name="v1",
        system_prompt="Research v1",
        cases=[
            {
                "case_key": "indet_then_fail",
                "user_message": "Search",
                "expected": {"required_tools": ["lit_search_papers"]},
            }
        ],
        executor_fn=two_trial_exec,
        trials=2,
    )
    assert rep2.cases[0]["verdict_status"] == "FAILED"
    assert rep2.cases[0]["trajectory_metrics"]["called_sequence"] == ["wrong_tool"]


@pytest.mark.asyncio
async def test_judge_retry_policy_changes_frozen_version_and_records_metadata() -> None:
    from packages.evaluation.judge import AnswerQualityJudge, FrozenJudgeProfile, JudgeRequest

    base = FrozenJudgeProfile(
        provider="fake",
        model="deepseek-v4.1",
        temperature=0.0,
        max_tokens=512,
        timeout_seconds=30.0,
        profile_id="p1",
        credential_ref="c1",
        retry_on_unparseable_non_thinking=False,
    )
    with_retry = FrozenJudgeProfile(
        provider="fake",
        model="deepseek-v4.1",
        temperature=0.0,
        max_tokens=512,
        timeout_seconds=30.0,
        profile_id="p1",
        credential_ref="c1",
        retry_on_unparseable_non_thinking=True,
    )
    assert base.identity_hash != with_retry.identity_hash
    assert base.evaluator_version != with_retry.evaluator_version

    class _FakeClient:
        async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
            return "not-json"

        async def complete_non_thinking(self, *, system_prompt: str, user_prompt: str) -> str:
            return (
                '{"scores":{"instruction_coverage":2,"evidence_grounding":2,'
                '"factual_consistency":2,"actionability":2,"clarity":2},'
                '"rationale":"clean retry"}'
            )

    j_no_retry = AnswerQualityJudge(base, _FakeClient())
    v1 = await j_no_retry.judge(JudgeRequest(question="q", answer="a"))
    assert v1["status"] == "UNPARSEABLE"

    j_retry = AnswerQualityJudge(with_retry, _FakeClient())
    v2 = await j_retry.judge(JudgeRequest(question="q", answer="a"))
    assert v2["status"] == "SCORED"
    assert v2["retry_attempted"] is True
    assert v2["retry_reason"] == "judge_output_not_json"

    # Frozen manifest round-trip with retry_on_unparseable_non_thinking=True
    from packages.evaluation.judge import judge_profile_from_manifest
    from packages.evaluation.reproducibility import default_evaluator_manifest

    manifest = default_evaluator_manifest(judge_profile=with_retry)
    rebuilt = judge_profile_from_manifest(manifest)
    assert rebuilt is not None
    assert rebuilt.retry_on_unparseable_non_thinking is True
    assert rebuilt.evaluator_version == with_retry.evaluator_version
