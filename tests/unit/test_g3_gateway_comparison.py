"""Synthetic gateway comparison observations; no provider or database access."""

from decimal import Decimal

import pytest

from packages.evaluation.gateway_comparison import summarize
from packages.evaluation.models import EvaluationExperimentCaseResult, PricingSnapshot

SIG = "a" * 64
MODEL = "deepseek-flash"


def _snapshot(mode="auto"):
    return {
        "primary": {
            "model": MODEL,
            "provider": "deepseek",
            "gateway_adapter": "native",
            "reasoning_mode": mode,
            "reasoning_modes": ["off", "low", "high"],
        },
        "comparable": True,
        "signature": SIG,
    }


def _pricing():
    return PricingSnapshot(
        model=MODEL,
        provider="deepseek",
        currency="CNY",
        input_price_per_1m=Decimal("4"),
        output_price_per_1m=Decimal("8"),
        cached_input_price_per_1m=Decimal("1"),
    )


def _call(**kw):
    return {
        "status": "ok",
        "operation": "stream",
        "attempt_count": 1,
        "provider": "deepseek",
        "model": MODEL,
        "gateway_adapter": "native",
        "gateway_signature": SIG,
        "reasoning_mode": "low",
        "input_tokens": 100,
        "cached_tokens": 40,
        "output_tokens": 10,
        "total_tokens": 110,
        "estimated_cost": 999,
        "currency": "CNY",
        **kw,
    }


def _case(*calls, **evidence):
    return EvaluationExperimentCaseResult(
        status="SUCCEEDED",
        observation={
            "timing": {
                "gateway_calls": list(calls),
                "billing": {
                    "collection_complete": True,
                    "provider_attempt_count": len(calls),
                    "known_usage_count": len(calls),
                    "known_cost_count": len(calls),
                },
            },
            **evidence,
        },
    )


def _row(*cases, snapshot=None, production=SIG):
    return summarize(
        cases,
        snapshot=snapshot or _snapshot(),
        pricing=_pricing(),
        production_signature=production,
    )


def test_mixed_auto_counts_each_call_but_prices_and_counts_failures_per_case():
    a = _case(
        _call(first_content_ms=10, output_tokens_per_second=15),
        _call(reasoning_mode="high", first_content_ms=30, output_tokens_per_second=25),
    )
    b = _case(_call(first_reasoning_ms=3, status="error", failure_code="MODEL_TIMEOUT"))
    b.observed_agent_status = "FAILED"
    b.observed_agent_failure_code = "MODEL_TIMEOUT"
    row = _row(a, b)
    assert row["cases"] == 2 and row["failures"] == row["timeouts"] == 1
    assert row["parity"] == "match" and row["mode"] == "mixed"
    assert row["content_n"] == 2 and row["p50_ms"] == 20 and row["p95_ms"] == 29
    assert row["tokens_per_second"] == 20
    assert row["cache_ratio"] == 0.4
    assert row["cost_per_case"] == Decimal("0.00054")
    assert row["cache_savings"] == Decimal("0.00036") and row["currency"] == "CNY"


@pytest.mark.parametrize(
    "change",
    [
        {"gateway_signature": "b" * 64},
        {"gateway_adapter": "litellm"},
        {"model": "deepseek-pro"},
        {"provider": "openai"},
        {"reasoning_mode": "high"},
        {"fallback_used": True},
    ],
)
def test_receipt_drift_cannot_match_frozen_fixed_mode(change):
    row = _row(_case(_call(), _call(**change)), snapshot=_snapshot("low"))
    assert row["parity"] == "mismatch"


def test_incomplete_history_and_missing_production():
    assert _row(_case(_call()), production=None)["parity"] == "unknown"
    assert _row(_case(_call()), production="b" * 64)["parity"] == "mismatch"
    row = _row(_case(_call()), snapshot={**_snapshot(), "comparable": False})
    assert row["parity"] == "unknown" and row["signature"] is None
    empty = _row()
    assert empty["cases"] == 0 and empty["failures"] is None
    assert empty["parity"] == "unknown"
    old = _row(EvaluationExperimentCaseResult(status="FAILED", observation={}))
    assert old["failures"] == 1 and old["parity"] == "unknown"
    for key in (
        "content_n",
        "p50_ms",
        "cache_ratio",
        "graded",
        "correct",
        "cost_per_case",
        "truncated",
    ):
        assert old[key] is None


@pytest.mark.parametrize("variant", ["missing", "retry", "partial", "inconsistent"])
def test_unknown_billing_is_not_zero_or_just_the_successful_subset(variant):
    b = _case(_call())
    timing = b.observation["timing"]
    if variant == "missing":
        timing["gateway_calls"][0].pop("cached_tokens")
    elif variant == "retry":
        timing["gateway_calls"][0]["attempt_count"] = 2
    elif variant == "partial":
        timing["billing"]["collection_complete"] = False
    else:
        timing["gateway_calls"][0]["cached_tokens"] = 101
    row = _row(_case(_call()), b)
    assert row["cache_ratio"] is row["cost_per_case"] is row["cache_savings"] is None


def test_projection_rejects_text_and_never_guesses_content_or_grades():
    raw = "private@example.invalid"
    case = _case(
        _call(
            model=raw,
            gateway_signature=raw,
            first_content_ms=True,
            first_reasoning_ms=12,
            output_tokens_per_second=float("inf"),
        ),
        scoring={
            "task_success": "PASS",
            "scorers": [{"role": "REQUIRED", "type": "LEGACY_EVALUATOR", "status": "PASS"}],
        },
        answer=raw,
    )
    row = _row(case)
    assert raw not in repr(row) and row["parity"] == "unknown"
    assert row["p50_ms"] is row["tokens_per_second"] is row["graded"] is None


def test_unbound_status_and_keyword_checks_cannot_claim_correct_answers():
    for kind in ("STRUCTURED_ASSERTION", "SEMANTIC_JUDGE", "HUMAN_REVIEW"):
        row = _row(
            _case(
                scoring={
                    "scorers": [{"type": kind, "status": "PASS", "role": "REQUIRED", "value": 1}]
                }
            )
        )
        assert row["graded"] is row["correct"] is None


def test_independent_answer_scorers_count_cases_once():
    def grade(status):
        return {"role": "REQUIRED", "type": "NUMERIC_TOLERANCE", "status": status}

    row = _row(
        _case(scoring={"scorers": [grade("PASS"), grade("PASS")]}),
        _case(scoring={"scorers": [grade("FAIL")]}),
        _case(scoring={"scorers": [grade("UNKNOWN")]}),
    )
    assert row["graded"] == 2 and row["correct"] == 1


def test_tool_argument_and_success_cannot_be_stitched_from_different_calls():
    expected = {"expected_arguments_hash": "d" * 64, "expected_tool_identity": "tool"}
    failed = {"identity": "tool", "arguments_hash": "d" * 64, "status": "FAILED"}
    wrong = {"identity": "tool", "arguments_hash": "e" * 64, "status": "SUCCEEDED"}
    case = _case(category="TOOL", scoring=expected, executed_calls=[failed, wrong])
    row = _row(case)
    assert row["tool_cases"] == row["tool_args_ok"] == 1
    assert row["tool_success"] == 0
    proposal = _row(_case(category="TOOL", scoring=expected, tool_calls=[wrong]))
    assert proposal["tool_success"] is proposal["tool_args_ok"] is None


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other", ["UNKNOWN_OUTCOME", "FAILED", "CANCELLED", "RUNNING"])
def test_same_arguments_distinct_actions_require_all_successes(other, reverse):
    ok = {
        "logical_action_id": "a",
        "identity": "tool",
        "arguments_hash": "d" * 64,
        "status": "SUCCEEDED",
    }
    calls = [ok, {**ok, "logical_action_id": "b", "status": other}]
    case = _case(
        category="TOOL",
        scoring={"expected_arguments_hash": "d" * 64, "expected_tool_identity": "tool"},
        executed_calls=calls[::-1] if reverse else calls,
    )
    row = _row(case)
    assert row["tool_cases"] == row["tool_args_ok"] == 1
    assert row["tool_success"] == 0


@pytest.mark.parametrize("source", ["approval_facts", "action_calls", "execution_evidence"])
def test_parallel_execution_projections_can_veto_success(source):
    action = {"identity": "tool", "logical_action_id": "a", "status": "SUCCEEDED"}
    adverse = {"logical_action_id": "b", "kind": "APPROVAL", "execution_status": "UNKNOWN_OUTCOME"}
    if source == "action_calls":
        adverse = {**action, "logical_action_id": "b", "status": "UNKNOWN_OUTCOME"}
    assert _row(_case(executed_calls=[action], **{source: [adverse]}))["tool_success"] == 0


@pytest.mark.parametrize(
    "operation,parity", [("generate", "mismatch"), (None, "unknown"), ("invalid", "unknown")]
)
def test_only_explicit_stream_can_certify_first_content_and_parity(operation, parity):
    call = _call(operation=operation, first_content_ms=1)
    row = _row(_case(call))
    assert row["parity"] == parity
    assert row["p50_ms"] is row["p95_ms"] is row["content_n"] is None
    mixed = _row(_case(call, _call(first_content_ms=200)))
    assert mixed["content_n"] == 1 and mixed["p50_ms"] == mixed["p95_ms"] == 200
    assert mixed["parity"] == parity


@pytest.mark.parametrize(
    "flags,expected",
    [
        ([], None),
        ([False, False], 0),
        ([True, True], 1),
        ([None, True, False], 1),
        ([False, None], None),
        ([0, 1], None),
        (["false"], None),
    ],
)
def test_truncation_is_strict_and_counted_per_case(flags, expected):
    case = _case(*[_call(output_limit_reached=f) for f in flags], truncated=True)
    assert _row(case)["truncated"] == expected


def test_case_and_call_error_codes_are_counted_once():
    a = _case(_call(failure_code="EVALUATION_CASE_TIMEOUT", status="error"))
    a.failure_code = "EVALUATION_CASE_TIMEOUT"
    b = _case(_call(failure_code="MODEL_OUTPUT_TRUNCATED", output_limit_reached=True))
    b.observed_agent_failure_code = "MODEL_OUTPUT_TRUNCATED"
    c = _case()
    c.status = "FAILED"
    c.failure_code = "MODEL_OUTPUT_TRUNCATED"
    d = _case(_call(failure_code="EVALUATION_CASE_TIMEOUT", status="error"))
    e = _case(_call(failure_code="MODEL_OUTPUT_TRUNCATED", status="error"))
    row = _row(a, b, c, d, e)
    assert row["timeouts"] == 2 and row["truncated"] == 3
    assert _row(_case(_call(output_limit_reached=False)), _case(_call()))["truncated"] is None


def test_incomplete_collection_cannot_certify_non_truncation_or_parity():
    case = _case(_call(output_limit_reached=False))
    case.observation["timing"]["billing"]["collection_complete"] = False
    row = _row(case)
    assert row["truncated"] is None and row["parity"] == "unknown"
    case.observation["trajectory_steps"] = [{"error_code": "MODEL_OUTPUT_TRUNCATED"}]
    assert _row(case)["truncated"] == 1


def test_full_execution_and_missing_status_are_distinct():
    call = {"identity": "tool", "arguments_hash": "d" * 64}
    completed = {**call, "status": "SUCCEEDED"}
    case = _case(
        category="TOOL",
        executed_calls=[completed],
        scoring={"expected_tool_identity": "tool", "expected_arguments_hash": "d" * 64},
    )
    row = _row(case)
    assert row["tool_success"] == row["tool_args_ok"] == 1
    case.observation["executed_calls"].append(call)
    assert _row(case)["tool_success"] is None


def _judged_case():
    case = _case(
        _call(),
        cost_status="KNOWN",
        aggregate_billing_complete=True,
        judge_attempts=[{"status": "PRICED", "cost_amount": "0.2", "cost_currency": "CNY"}],
    )
    case.cost_amount = Decimal("0.20036")
    case.cost_currency = "CNY"
    return case


def test_settlement_includes_judge_and_is_not_added_twice():
    row = _row(_judged_case(), _case(_call()))
    assert row["cost_per_case"] == Decimal("0.10036")
    assert row["cache_savings"] == Decimal("0.00024")


@pytest.mark.parametrize(
    "issue",
    [
        "unknown_judge",
        "missing_settlement",
        "missing_recovery",
        "mixed_currency",
        "partial_agent",
        "missing_usage",
        "unavailable_status",
        "partial_settlement",
    ],
)
def test_never_reprice_only_agent_when_case_billing_is_incomplete(issue):
    case = _judged_case()
    obs = case.observation
    if issue == "unknown_judge":
        obs["judge_attempts"].append({"status": "UNKNOWN"})
    elif issue == "missing_settlement":
        case.cost_amount = None
    elif issue == "missing_recovery":
        obs["recovery_missing_fields"] = ["judge_billing"]
    elif issue == "mixed_currency":
        obs["judge_attempts"][0]["cost_currency"] = "USD"
    elif issue == "partial_agent":
        obs["timing"]["billing"]["collection_complete"] = False
    elif issue == "missing_usage":
        obs["timing"]["billing"]["known_usage_count"] = 0
    elif issue == "unavailable_status":
        obs["cost_status"] = "JUDGE_COST_UNAVAILABLE"
    elif issue == "partial_settlement":
        obs["aggregate_billing_complete"] = False
    row = _row(_case(_call()), case)
    assert row["cost_per_case"] is row["currency"] is row["cache_savings"] is None


def test_default_allows_request_override_without_weakening_fixed_modes():
    snapshot = _snapshot("default")
    snapshot["primary"]["reasoning_modes"] = []
    call = _case(_call(reasoning_mode="off"))
    assert _row(call, snapshot=snapshot)["parity"] == "match"
    assert _row(call, snapshot=_snapshot("high"))["parity"] == "mismatch"
    assert _row(_case(_call(reasoning_mode="high")), snapshot=snapshot)["parity"] == "mismatch"


def test_default_aliyun_override_with_empty_declared_modes():
    snapshot = _snapshot("default")
    route = {"provider": "openai-compatible", "model": "deepseek-v4.1-flash-1214"}
    snapshot["primary"].update(route, reasoning_modes=[])
    case = _case(_call(**route, reasoning_mode="off"))
    assert _row(case, snapshot=snapshot)["parity"] == "match"
    assert _row(case, snapshot=snapshot)["cost_per_case"] is None


def test_missing_judge_in_total_and_conflicting_receipt_are_not_priced():
    case = _judged_case()
    case.observation["judge_attempts"][0]["cost_amount"] = "0.00001"
    case.cost_amount = Decimal("0.00036")
    assert _row(case)["cost_per_case"] is None
    case.cost_amount += Decimal("0.00001")
    assert _row(case)["cost_per_case"] == case.cost_amount
    case.observation["timing"]["gateway_calls"][0]["total_tokens"] = 111
    assert _row(case)["cost_per_case"] is None
