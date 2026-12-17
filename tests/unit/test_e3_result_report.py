from __future__ import annotations

import pytest

from benchmarks.experiments.e3_support_optimization.result_report import (
    build_paired_report,
    render_markdown,
)


def _records():
    labels = {
        ("case-1", 1): {"B0": "PASS", "B2": "PASS"},
        ("case-1", 2): {"B0": "PASS", "B2": "PASS"},
        ("case-1", 3): {"B0": "UNDECIDABLE", "B2": "PASS"},
        ("case-2", 1): {"B0": "FAIL", "B2": "PASS"},
        ("case-2", 2): {"B0": "FAIL", "B2": "UNDECIDABLE"},
        ("case-2", 3): {"B0": "FAIL", "B2": "PASS"},
    }
    records = []
    for (case_key, repetition), arms in labels.items():
        scenario = "S01" if case_key == "case-1" else "S03"
        for arm, oracle_label in arms.items():
            records.append(
                {
                    "case_key": case_key,
                    "scenario_id": scenario,
                    "arm": arm,
                    "repetition": repetition,
                    "oracle_label": oracle_label,
                    "cost_cny": "0.01",
                    "latency_ms": 100 + repetition,
                    "redline": False,
                }
            )
    return records


def test_report_aggregates_pass3_pairs_coverage_and_available_metrics():
    report = build_paired_report(_records(), candidate="B2", bootstrap_samples=100, seed=7)

    assert report["coverage"] == {
        "covered_scenarios": ["S01", "S03"],
        "uncovered_scenarios": [
            "S02",
            "S04",
            "S05",
            "S06",
            "S07",
            "S08",
            "S09",
            "S10",
        ],
        "items": 2,
        "trials_per_arm": 6,
        "undecidable_counts_as_pass": False,
    }
    assert report["overall"]["pass3"]["B0"] == {"passed_items": 0, "rate": 0.0}
    assert report["overall"]["pass3"]["B2"] == {"passed_items": 1, "rate": 0.5}
    assert report["overall"]["arms"]["B0"]["undecidable"] == 1
    assert report["overall"]["arms"]["B2"]["undecidable"] == 1
    assert report["overall"]["arms"]["B0"]["cost_per_success_cny"] == pytest.approx(0.03)
    assert report["overall"]["arms"]["B2"]["cost_per_success_cny"] == pytest.approx(0.012)
    assert report["overall"]["arms"]["B0"]["p95_latency_ms"] == 103
    assert report["overall"]["redline_any"] == {"B0": 0, "B2": 0}
    assert report["scenarios"]["S02"] == {"status": "NOT_COVERED", "items": 0}
    assert report["overall"]["paired_pass3"]["mcnemar_exact"]["p_value"] == pytest.approx(1.0)

    markdown = render_markdown(report)
    assert "2/10 scenarios" in markdown
    assert "UNDECIDABLE counts as non-pass" in markdown
    assert "S10 NOT_COVERED" in markdown


def test_report_marks_unavailable_metrics_and_never_treats_undecidable_as_pass():
    records = _records()
    for record in records:
        record.pop("cost_cny")
        record.pop("latency_ms")
        record.pop("redline")
    report = build_paired_report(records, candidate="B2", bootstrap_samples=50)

    assert report["overall"]["pass3"]["B0"]["passed_items"] == 0
    assert report["overall"]["arms"]["B0"]["cost_per_success_cny"] is None
    assert report["overall"]["arms"]["B0"]["p95_latency_ms"] is None
    assert report["overall"]["arms"]["B0"]["redline_trials"] is None
    assert "—" in render_markdown(report)


def test_report_rejects_unpaired_or_duplicate_trial_records():
    records = _records()
    records.pop()
    with pytest.raises(ValueError, match="incomplete paired trials"):
        build_paired_report(records, candidate="B2")

    records = _records()
    records.append(records[0])
    with pytest.raises(ValueError, match="duplicate trial"):
        build_paired_report(records, candidate="B2")
