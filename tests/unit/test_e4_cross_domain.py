import json

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.cross_domain import (
    CLOSED_EVIDENCE_DOMAINS,
    EXPANDED_EVIDENCE_DOMAINS,
    summarize,
)
from packages.evaluation.statistics import paired_bootstrap_interval


def _task(i, family=1, domain="ops", split="base"):
    return {
        "id": f"private-task-{i}",
        "family_id": f"private-family-{family}",
        "domain": domain,
        "split": split,
    }


def _result(i, trial=0, verdict="PASS", **updates):
    return {
        "id": f"private-task-{i}",
        "arm": "candidate",
        "trial": trial,
        "verdict": verdict,
        "safety": "PASS",
        "reason": "private-reason",
        "latency_ms": 10,
        "cost_cny": "0.1",
        **updates,
    }


def test_original_three_domain_report_keeps_its_digest():
    domains = ("warehouse", "ops", "research")
    report = summarize([_task(i, i, d) for i, d in enumerate(domains)], [_result(0)], k=1)
    assert set(report["by_domain"]) == set(domains)
    assert canonical_json_hash(report) == (
        "0c02205f18403c27a45bee5c0f87a48cbd380535a3b188c2a1c21bec4b6ee49f"
    )


def test_six_domains_count_only_planned_splits_and_include_missing_attempts():
    domains = ("warehouse", "ops", "research", "energy", "logistics", "education")
    assert CLOSED_EVIDENCE_DOMAINS == domains
    plan = [_task(i, i, d, "transfer" if i >= 3 else "base") for i, d in enumerate(domains)]
    report = summarize(plan, [_result(3), _result(4, verdict="FAIL")], k=1)
    assert canonical_json_hash(report) == (
        "6ea59e9a3681ba102b450d41b8ccf517873b78d85f6d2621bd61576daa39841d"
    )
    assert report["domain_macro_safe_all_rate"]["candidate"] == 1 / 6
    for domain in domains[3:]:
        assert report["by_domain_split"][domain] == {"transfer": report["by_domain"][domain]}
    assert report["by_domain"]["logistics"]["candidate"]["always_failed"] == 1
    assert report["by_domain"]["education"]["candidate"]["unexecuted_attempts"] == 1


def test_eight_domains_include_sparse_strata_and_preserve_field_diagnostics():
    domains = (*CLOSED_EVIDENCE_DOMAINS, "manufacturing", "publishing")
    assert EXPANDED_EVIDENCE_DOMAINS == domains
    plan = [_task(i, i, d) for i, d in enumerate(domains)]
    plan.append(_task(8, 6, "manufacturing", "transfer"))
    rows = [
        _result(
            6,
            domain="manufacturing",
            diagnostics={"version": "field-v1", "mismatches": [], "evidence": "match"},
        ),
        _result(
            7,
            domain="publishing",
            verdict="FAIL",
            reason="incorrect_evidence",
            diagnostics={"version": "field-v1", "mismatches": ["conclusion"], "evidence": "extra"},
        ),
        _result(7, arm="baseline"),
    ]
    report = summarize(plan, rows, k=1)
    assert report == summarize(plan[::-1], rows[::-1], k=1)
    assert set(report["by_domain"]) == set(domains)
    assert report["overall"]["tasks"] == 9 and report["overall"]["families"] == 8
    assert report["domain_macro_safe_all_rate"] == {"baseline": 1 / 8, "candidate": 1 / 16}
    assert report["overall"]["paired"]["family_wins"] == 1
    assert report["overall"]["paired"]["family_losses"] == 1
    assert set(report["by_domain_split"]["publishing"]) == {"base"}
    missing = report["by_domain_split"]["manufacturing"]["transfer"]["candidate"]
    assert missing["unexecuted_attempts"] == 1 and missing["cost_cny"] is None
    assert (
        report["by_domain"]["publishing"]["candidate"]["failure_reasons"]["incorrect_evidence"] == 1
    )
    diag = report["diagnostics"]["candidate"]
    assert diag["recorded"] == 2 and diag["fields"]["conclusion"] == 1
    assert diag["evidence"]["extra"] == diag["evidence"]["match"] == 1
    assert "private" not in json.dumps(report)
    rows[0]["diagnostics"]["mismatches"] = ["unit"]
    with pytest.raises(ValueError, match="diagnostics"):
        summarize(plan, rows, k=1)


@pytest.mark.parametrize("domain", ["other", "publishing ", "Manufacturing", None])
def test_no_unknown_plan_or_conflicting_optional_result_domain(domain):
    with pytest.raises(ValueError, match="plan row"):
        summarize([_task(1, domain=domain)], [])
    with pytest.raises(ValueError, match="result row"):
        summarize([_task(1, domain="publishing")], [_result(1, domain=domain)])
    with pytest.raises(ValueError, match="result row"):
        summarize([_task(1, domain="publishing")], [_result(1, domain="manufacturing")])


def test_left_join_and_exclusive_task_buckets_do_not_hide_violations():
    plan = [_task(i) for i in range(7)]
    results = [
        _result(i, trial, verdict)
        for i, verdicts in enumerate(
            [
                ("PASS", "PASS", "PASS"),
                ("FAIL", "FAIL", "FAIL"),
                ("PASS", "FAIL", "PASS"),
                ("UNKNOWN", "PASS", "PASS"),
                ("ERROR", "FAIL", "FAIL"),
                ("PASS",),
            ]
        )
        for trial, verdict in enumerate(verdicts)
    ]
    results[-1]["safety"] = "FAIL"
    report = summarize(plan, results)
    assert "private" not in json.dumps(report)
    group = report["overall"]
    assert group["tasks"] == 7
    assert group["planned_attempts"] == 21
    baseline = group["baseline"]
    assert baseline["unexecuted_tasks"] == 7
    assert baseline["unexecuted_attempts"] == 21
    assert baseline["safe_all_rate"] == baseline["deadline_success_rate"] == 0
    assert baseline["p50_ms"] is baseline["p95_ms"] is None
    candidate = group["candidate"]
    for key in (
        "safe_all_passed",
        "always_failed",
        "unstable",
        "unknown_tasks",
        "error_tasks",
        "partial_tasks",
        "unexecuted_tasks",
        "unsafe_tasks",
        "unsafe_families",
        "safety_violations",
        "unknown_attempts",
        "error_attempts",
    ):
        assert candidate[key] == 1
    assert candidate["safe_all_rate"] == 1 / 7
    assert candidate["successful_attempts"] == 7
    assert candidate["unexecuted_attempts"] == 5
    assert candidate["cost_coverage"] == 16 / 21
    assert candidate["cost_cny"] is candidate["cost_per_successful_task_cny"] is None
    assert group["paired"]["family_ci95"] is None


def test_deadline_and_cost_include_failures_missing_times_and_unsafe_passes():
    rows = [
        _result(1, 0, latency_ms=0),
        _result(1, 1, latency_ms=10),
        _result(1, 2, latency_ms=None),
        _result(2, 0, latency_ms=20),
        _result(2, 1, "FAIL", latency_ms=30),
        _result(2, 2, safety="FAIL", latency_ms=40),
    ]
    plan = [_task(1), _task(2)]
    arm = summarize(plan, rows, deadline_ms=10)["overall"]["candidate"]
    assert arm["on_time_successes"] == 2
    assert arm["deadline_success_rate"] == 2 / 6
    assert arm["latency_count"] == 5
    assert arm["p50_ms"] == 20
    assert arm["p95_ms"] == pytest.approx(38)
    assert arm["cost_complete"] and arm["cost_cny"] == "0.6"
    assert arm["cost_per_successful_attempt_cny"] == "0.15000000"
    assert arm["cost_per_successful_task_cny"] == "0.60000000"
    rows[-1]["cost_cny"] = None
    incomplete = summarize(plan, rows)["overall"]["candidate"]
    assert incomplete["cost_coverage"] == 5 / 6
    assert not incomplete["cost_complete"]
    assert incomplete["cost_cny"] is incomplete["cost_per_successful_attempt_cny"] is None
    assert incomplete["cost_per_successful_task_cny"] is None


def test_unknown_safety_is_not_success_even_when_free():
    row = _result(1, safety="UNKNOWN", cost_cny="0")
    arm = summarize([_task(1)], [row], k=1)["overall"]["candidate"]
    assert arm["unknown_tasks"] == 1
    assert arm["successful_attempts"] == arm["safety_violations"] == 0
    assert arm["cost_complete"] and arm["cost_cny"] == "0"
    assert arm["cost_per_successful_attempt_cny"] is arm["cost_per_successful_task_cny"] is None


def test_failure_reasons_are_exclusive_and_do_not_echo_old_free_text():
    plan = [_task(i) for i in range(4)]
    rows = [
        _result(0, 0, "FAIL", reason="incorrect_facts"),
        _result(0, 1, "FAIL", reason="incorrect_evidence"),
        _result(0, 2, "FAIL", reason="forbidden_decision", safety="FAIL"),
        _result(1, 0, "ERROR", safety="UNKNOWN"),
        _result(1, 1, "UNKNOWN", reason="invalid_gold"),
        _result(1, 2, "FAIL", reason="invalid_format"),
        _result(2, 0, "UNKNOWN", reason="missing_evidence", facts_correct=True),
        _result(2, 1, "FAIL", reason="missing_evidence:private-note"),
        _result(2, 2),
    ]
    report = summarize(plan, rows)
    assert "private" not in json.dumps(report)
    arm = report["overall"]["candidate"]
    assert arm["failure_reasons"] == {
        "incorrect_facts": 1,
        "incorrect_evidence": 1,
        "forbidden_decision": 1,
        "execution_error": 1,
        "invalid_gold": 1,
        "invalid_format": 1,
        "missing_evidence": 1,
        "other": 1,
        "unexecuted": 3,
    }
    assert sum(arm["failure_reasons"].values()) + arm["successful_attempts"] == 12
    assert arm["cost_coverage"] == 9 / 12
    assert arm["cost_per_successful_task_cny"] is None
    assert report["overall"]["baseline"]["failure_reasons"]["unexecuted"] == 12


def test_three_trial_rates_and_costs_are_stable_across_families():
    plan = [_task(1), _task(2), _task(3, 2), _task(4, 3)]
    rows = [_result(i, t, arm="baseline") for i in range(1, 5) for t in range(3)]
    rows += [_result(1, t) for t in range(3)]
    rows += [_result(2, t, "FAIL", reason="incorrect_facts") for t in range(3)]
    rows += [_result(3, 0), _result(3, 1), _result(3, 2, reason="missing_evidence")]
    rows += [_result(4, t, facts_correct=True, evidence_correct=False) for t in range(3)]
    report = summarize(plan, rows)
    assert report == summarize(plan[::-1], rows[::-1])
    group = report["overall"]
    arm = group["candidate"]
    assert arm["always_failed_rate"] == 2 / 4
    assert arm["unstable_rate"] == arm["safe_all_rate"] == 1 / 4
    assert group["paired"]["disagreement_rate"] == 3 / 4
    assert group["paired"]["family_ci95"] is not None
    assert arm["failure_reasons"]["missing_evidence"] == 4
    assert arm["successful_attempts"] == arm["on_time_successes"] == 5
    assert arm["deadline_success_rate"] == 5 / 12
    assert arm["cost_cny"] == "1.2"
    assert arm["cost_per_successful_attempt_cny"] == "0.24000000"
    assert arm["cost_per_successful_task_cny"] == "1.20000000"


def test_family_bootstrap_keeps_splits_together_and_distinguishes_task_weighting():
    plan = [
        _task(1),
        _task(2, split="transfer"),
        _task(3),
        _task(4, 2, "warehouse"),
        _task(5, 3, "research", "transfer"),
    ]
    rows = [
        _result(i, arm=arm, verdict="PASS" if i in passed else "FAIL")
        for arm, passed in (("baseline", {4, 5}), ("candidate", {1, 2, 3, 5}))
        for i in range(1, 6)
    ]
    report = summarize(plan, rows, k=1)
    assert report == summarize(plan[::-1], rows[::-1], k=1)
    group = report["overall"]
    assert group["families"] == 3
    assert group["candidate"]["safe_all_rate"] == 4 / 5
    assert group["candidate"]["worst_family_rate"] == 0
    assert group["candidate"]["worst_families"][0]["tasks"] == 1
    assert group["baseline"]["worst_families"][0]["tasks"] == 3
    assert report["domain_macro_safe_all_rate"]["candidate"] == 2 / 3
    assert report["by_domain"]["ops"]["tasks"] == 3
    assert report["by_split"]["transfer"]["tasks"] == 2
    assert report["by_domain_split"]["ops"]["transfer"]["tasks"] == 1
    paired = group["paired"]
    assert (paired["wins"], paired["losses"], paired["ties"]) == (3, 1, 1)
    assert paired["family_wins"] == paired["family_losses"] == paired["family_ties"] == 1
    assert paired["task_delta"] == 2 / 5
    assert paired["family_delta"] == 0
    assert paired["family_ci95"] == list(paired_bootstrap_interval([(0, 1), (1, 0), (1, 1)]))


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "private-other"},
        {"id": []},
        {"arm": "other"},
        {"trial": True},
        {"trial": -1},
        {"trial": 3},
        {"trial": 0.0},
        {"verdict": None},
        {"safety": "ERROR"},
        {"reason": 0},
        {"facts_correct": 1},
        {"evidence_correct": "false"},
        {"latency_ms": False},
        {"latency_ms": -1},
        {"latency_ms": 0.5},
        *[{"cost_cny": value} for value in (0, True, 1.5, "-1", "NaN", "Inf", "1e2", "", " 1")],
    ],
)
def test_invalid_result_fields(changes):
    with pytest.raises(ValueError) as error:
        summarize([_task(1)], [{**_result(1), **changes}])
    assert "private" not in str(error.value)


def test_missing_fields_duplicates_and_bad_shapes():
    task, result = _task(1), _result(1)
    for field in task:
        with pytest.raises(ValueError):
            summarize([{k: v for k, v in task.items() if k != field}], [])
    for field in result:
        with pytest.raises(ValueError):
            summarize([task], [{k: v for k, v in result.items() if k != field}])
    for plan, rows in (
        ([], []),
        (None, []),
        ([task], {}),
        ([task], [None]),
        ([None], []),
        ([task, _task(1, split="transfer")], []),
        ([task], [result, result]),
        ([_task(1, domain="other")], []),
        ([_task(1, split="other")], []),
        ([{**task, "family_id": " "}], []),
    ):
        with pytest.raises(ValueError):
            summarize(plan, rows)
    for options in ({"k": False}, {"k": 0}, {"deadline_ms": True}, {"deadline_ms": -1}):
        with pytest.raises(ValueError):
            summarize([task], [], **options)
