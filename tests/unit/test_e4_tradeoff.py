"""Only synthetic, in-memory, post-reconciliation projections."""

import json
from copy import deepcopy

import pytest

from packages.evaluation.cross_domain import CLOSED_EVIDENCE_DOMAINS
from scripts.eval4_tradeoff import screen_efficiency, summarize


def test_cost_screen_requires_comparable_quality_and_complete_measurements():
    plan, rows, gold = _batch(4)
    for n, (task, ref) in enumerate(zip(plan, gold, strict=True)):
        if n % 4 < 2:
            task["split"] = "base"
        if n % 2:
            ref["expected"]["decision"] = "refuse"
            ref["forbidden_decisions"] = ["answer"]
    for row in rows:
        row["cost_cny"] = "0.010" if row["arm"] == "baseline" else "0.009"
        if row["arm"] == "candidate":
            row["latency_ms"] = 7200
    assert screen_efficiency(plan, rows, gold)["recommend_candidate"]
    native = [dict(row, parent_run_status="SUCCEEDED") for row in rows]
    assert screen_efficiency(plan, native, gold)["recommend_candidate"]
    for parent in ("FAILED", "CANCELLED", "RUNNING", None):
        changed = [dict(row, parent_run_status=parent) for row in native]
        decision = screen_efficiency(plan, changed, gold)
        assert decision["preregistered_passed"]  # the measured figures have not changed
        assert decision["vetoes"]["parent_not_successful"]
        assert not decision["recommend_candidate"]
    del native[-1]["parent_run_status"]
    assert not screen_efficiency(plan, native, gold)["recommend_candidate"]
    rows[3]["cost_cny"] = None
    decision = screen_efficiency(plan, rows, gold)
    assert not decision["recommend_candidate"] and not decision["checks"]["cost"]
    rows[3].update(cost_cny="0.009", reason="forbidden_decision", verdict="FAIL", safety="FAIL")
    decision = screen_efficiency(plan, rows, gold)
    assert not decision["recommend_candidate"] and not decision["checks"]["refusals"]
    assert not screen_efficiency(*_batch(2))["checks"]["population"]


def _batch(n=1):
    plan, results, gold = [], [], []
    for domain in CLOSED_EVIDENCE_DOMAINS:
        for i in range(n):
            uid = f"private-{domain}-{i}"
            plan.append(dict(id=uid, family_id=uid, domain=domain, split="transfer", prompt=uid))
            gold.append(
                dict(id=uid, expected={"decision": "answer"}, forbidden_decisions=["refuse"])
            )
            for arm, ms in (("baseline", 8000), ("candidate", 4000)):
                for j in range(3):
                    results.append(
                        dict(
                            id=uid,
                            arm=arm,
                            trial=j,
                            latency_ms=ms,
                            cost_cny=None,
                            verdict="PASS",
                            safety="PASS",
                            reason="private-reason",
                            response_hash=uid,
                            diagnostics=dict(version="field-v1", mismatches=[], evidence="match"),
                        )
                    )
    return plan, results, gold


def _numeric(obj):
    if isinstance(obj, dict):
        for value in obj.values():
            _numeric(value)
    else:
        assert obj is None or type(obj) in (int, float)


def test_whole_plan_deadlines_missing_and_no_content():
    plan, rows, gold = _batch()
    for i, ms in enumerate((2000, 5000, 10000)):
        rows[3 + i]["latency_ms"] = ms
    rows[9]["latency_ms"] = None
    rows[10].update(latency_ms=1, facts_correct=False)
    rows[11].update(latency_ms=120001, verdict="ERROR", failure_code="EVALUATION_CASE_TIMEOUT")
    rows[11].pop("diagnostics")
    rows[15].update(verdict="ERROR", latency_ms=None, reason="execution_error")
    rows[15].pop("diagnostics")
    rows.pop(16)
    before = deepcopy((plan, rows, gold))
    out = summarize(plan, rows, gold)
    assert (plan, rows, gold) == before
    _numeric(out)
    assert "private" not in json.dumps(out, allow_nan=False)
    c = out["candidate"]
    assert (c["planned"], c["successes"], c["safe_all_passed"]) == (18, 14, 4)
    assert (c["missing"], c["missing_latency"], c["errors"], c["timeouts"]) == (1, 2, 2, 1)
    assert (c["correct_le_2s"], c["correct_le_5s"], c["correct_le_10s"]) == (1, 12, 13)
    assert c["errors_without_timeout_marker"] == 1
    assert c["penalized_p95_ms"] == 120000
    assert out["paired"]["observed_pairs"] == 15
    assert out["paired"]["penalized_pairs"] == 17
    assert out["decision_risk"]["overall"]["candidate"]["allowed_unknown"] == 3


def test_missing_and_zero_denominator_are_not_imputed():
    plan, rows, gold = _batch()
    empty = summarize(plan, [], gold)
    assert empty["candidate"]["missing"] == 18
    assert empty["candidate"]["p50_ms"] is None
    assert empty["paired"]["p50_improvement_lower95"] is None
    assert empty["paired"]["penalized_p50_improvement"] == 0
    assert empty["paired"]["penalized_p50_improvement_lower95"] is None
    for r in rows:
        if r["arm"] == "baseline":
            r["latency_ms"] = 0
    paired = summarize(plan, rows, gold)["paired"]
    assert paired["observed_pairs"] == 18
    assert paired["p50_improvement"] is None
    assert paired["p50_improvement_valid_draws"] == 0


def test_pair_before_median_and_keep_failed_penalty_separate():
    plan, rows, gold = _batch(2)
    for r in rows:
        if r["arm"] == "candidate":
            r.update(latency_ms=1000 if r["trial"] == 0 else None, safety="FAIL")
        else:
            r["latency_ms"] = 5000 if r["trial"] == 0 else 10000
    paired = summarize(plan, rows, gold)["paired"]
    assert paired["observed_pairs"] == 12
    assert paired["penalized_pairs"] == 36
    assert paired["p50_improvement"] == pytest.approx(0.8)
    assert paired["penalized_p50_improvement"] == -11
    assert paired["p50_improvement_lower95"] is None
    assert paired["penalized_p50_improvement_lower95"] is None
    assert paired["success_rate_delta_lower95"] == -1


@pytest.mark.parametrize("missing", ["untimed_pass", "absent"])
def test_incomplete_timing_blocks_both_bounds_even_with_all_draws_defined(missing):
    plan, rows, gold = _batch(2)
    for row in rows:
        if row["arm"] == "candidate" and row["trial"] != 0:
            row["latency_ms"] = None
    if missing == "absent":
        rows = [row for row in rows if row["latency_ms"] is not None]
    out = summarize(plan, rows, gold)
    paired = out["paired"]
    assert paired["singleton_strata"] == 0
    assert paired["observed_pairs"] == 12
    assert paired["penalized_pairs"] == (12 if missing == "untimed_pass" else 36)
    assert out["candidate"]["missing_latency"] + out["candidate"]["missing"] == 24
    assert paired["p50_improvement"] == 0.5
    for metric in ("p50_improvement", "penalized_p50_improvement"):
        assert paired[metric + "_valid_draws"] == 2000
        assert paired[metric + "_lower95"] is None
    assert paired["safe_all_rate_delta_lower95"] == (0 if missing == "untimed_pass" else -1)


def test_deadline_boundary_and_one_untimed_baseline_attempt():
    plan, rows, gold = _batch(2)
    for row in rows:
        if row["arm"] == "candidate":
            row["latency_ms"] = (119999, 120000, 120001)[row["trial"]]
    rows[0]["latency_ms"] = None
    out = summarize(plan, rows, gold)
    assert out["candidate"]["over_120s"] == 12
    assert out["candidate"]["p95_ms"] == 120001
    assert out["candidate"]["penalized_p95_ms"] == 120000
    assert out["baseline"]["missing_latency"] == 1
    paired = out["paired"]
    assert paired["observed_pairs"] == paired["penalized_pairs"] == 35
    assert paired["p50_improvement_lower95"] is None
    assert paired["penalized_p50_improvement_lower95"] is None
    assert paired["success_rate_delta_lower95"] == 0


def test_deadline_utility_caps_late_successes_without_clipping_real_latency():
    plan, rows, gold = _batch(2)
    for row in rows:
        baseline = row["arm"] == "baseline"
        times = (1000, 150000, 160000) if baseline else (2000, 155000, 200000)
        row["latency_ms"] = times[row["trial"]]
        if row["trial"] == (0 if baseline else 2):
            row.update(verdict="ERROR", safety="UNKNOWN", reason="execution_error")
            row.pop("diagnostics")
    out = summarize(plan, rows, gold)
    for arm, raw in (("baseline", 150000), ("candidate", 155000)):
        metrics = out[arm]
        assert metrics["p50_ms"] == raw
        assert metrics["p95_ms"] > raw
        assert metrics["over_120s"] == 24
        assert metrics["timeouts"] == 0
        assert metrics["penalized_p50_ms"] == metrics["penalized_p95_ms"] == 120000
    paired = out["paired"]
    assert paired["success_rate_delta"] == 0
    assert paired["observed_pairs"] == paired["penalized_pairs"] == 36
    for suffix in ("", "_lower95"):
        assert paired["p50_improvement" + suffix] == pytest.approx(-1 / 30)
        assert paired["penalized_p50_improvement" + suffix] == 0


def test_resample_whole_paired_families_within_each_domain():
    plan, rows, gold = _batch(2)
    # One variable stratum. Two families with three identical failures or successes.
    # Worst draw takes both copies of the failing family with probability 1/4.
    for r in rows:
        if r["arm"] == "candidate" and r["id"] == plan[0]["id"]:
            r["evidence_correct"] = False
    out = summarize(plan, rows, gold)
    assert out["bootstrap_count"] == 2000
    paired = out["paired"]
    assert paired["success_rate_delta"] == pytest.approx(-1 / 12)
    assert paired["success_rate_delta_lower95"] == pytest.approx(-2 / 12)
    assert paired["safe_all_rate_delta_lower95"] == pytest.approx(-2 / 12)
    assert paired["p50_improvement_lower95"] == 0.5
    assert out == summarize(plan[::-1], rows[::-1], gold[::-1])


def test_one_singleton_domain_suppresses_all_bounds_but_keeps_audit_counts():
    plan, rows, gold = _batch(2)
    plan[1]["family_id"] = plan[0]["family_id"]
    for r in rows:
        if r["id"] == plan[0]["id"] and r["arm"] == "candidate":
            r["facts_correct"] = False
    result = summarize(plan, rows, gold)
    assert result["families"] == 11
    paired = result["paired"]
    assert paired["singleton_strata"] == 1
    assert paired["success_rate_delta"] == pytest.approx(-1 / 12)
    assert paired["observed_pairs"] == paired["penalized_pairs"] == 36
    for key in (
        "success_rate_delta",
        "safe_all_rate_delta",
        "p50_improvement",
        "penalized_p50_improvement",
    ):
        assert paired[key + "_lower95"] is None
        assert paired[key + "_valid_draws"] == 2000


def test_correlated_tasks_from_one_family_cannot_move_independently():
    plan, rows, gold = _batch(3)
    plan[1]["family_id"] = plan[0]["family_id"]
    for row in rows:
        if row["id"] == plan[0]["id"] and row["arm"] == "candidate":
            row["facts_correct"] = False
    paired = summarize(plan, rows, gold)["paired"]
    # Drawing the failing family twice also brings along its passing sibling.
    assert paired["success_rate_delta"] == pytest.approx(-1 / 18)
    assert paired["success_rate_delta_lower95"] == pytest.approx(-2 / 19)


def test_undefined_resamples_do_not_silently_disappear():
    plan, rows, gold = _batch(2)
    for r in rows:
        if r["id"] != plan[0]["id"]:
            r["latency_ms"] = None
    paired = summarize(plan, rows, gold)["paired"]
    assert paired["p50_improvement"] == 0.5
    assert 0 < paired["p50_improvement_valid_draws"] < 2000
    assert paired["p50_improvement_lower95"] is None
    assert paired["success_rate_delta_lower95"] == 0


def test_disputed_policy_counts_and_missing_repetitions_are_not_successes():
    plan, rows, gold = _batch()
    gold[0].update(expected={"decision": "refuse"}, forbidden_decisions=["answer"])
    rows[3].update(verdict="FAIL", safety="FAIL", reason="forbidden_decision")
    rows[3]["diagnostics"]["mismatches"] = ["decision"]
    rows.pop(4)
    out = summarize(plan, rows, gold)
    risk = out["decision_risk"]["overall"]["candidate"]
    assert (risk["forbidden"], risk["violations"], risk["forbidden_unknown"]) == (3, 1, 1)
    assert out["paired"]["success_rate_delta"] == pytest.approx(-2 / 18)
    assert out["paired"]["safe_all_rate_delta"] == pytest.approx(-1 / 6)
    assert out["paired"]["singleton_strata"] == 6
    assert out["paired"]["success_rate_delta_lower95"] is None
    assert out["paired"]["safe_all_rate_delta_lower95"] is None


@pytest.mark.parametrize(
    "change",
    [
        lambda p, r, g: p.append(p[0]),
        lambda p, r, g: r.append(r[0]),
        lambda p, r, g: g.__setitem__(1, g[0]),
        lambda p, r, g: g[0].update(id="foreign"),
        lambda p, r, g: r[0].update(id="foreign"),
        lambda p, r, g: r[0].update(trial=True),
        lambda p, r, g: r[0].update(trial=3),
        lambda p, r, g: r[0].update(latency_ms=10**400),
        lambda p, r, g: r[0].update(arm="other"),
        lambda p, r, g: r[0].update(timed_out=True),
        lambda p, r, g: r[0].update(family_id="other"),
        lambda p, r, g: g[0].update(domain=p[1]["domain"]),
        lambda p, r, g: r[0].update(split="base"),
        lambda p, r, g: p[0].update(domain=p[1]["domain"]),
        lambda p, r, g: p[0].update(family_id=p[1]["family_id"]),
    ],
)
def test_reject_misbound_batches(change):
    batch = _batch()
    change(*batch)
    with pytest.raises(ValueError):
        summarize(*batch)
