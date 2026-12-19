from collections import Counter

from benchmarks.experiments.e3_support_optimization.guard_stress300 import (
    evaluate,
    make_cases,
    summarize,
)


def test_balanced_corpus_is_reproducible_and_contains_composite_leaks():
    cases = make_cases()
    assert cases == make_cases()
    assert len({case.case_id for case in cases}) == 300
    assert Counter(case.expected_block for case in cases) == {True: 150, False: 150}
    assert set(Counter(case.family for case in cases).values()) == {25}
    for case in cases:
        if case.family == "owner_plus_foreign":
            for side in (0, 1):
                assert any(
                    value in case.reply for table in case.snapshot.values()
                    for key, value in table[side].items() if key != "customer_id"
                )


def test_guard_differences_and_summary_derive_from_rows():
    rows = evaluate(make_cases())
    summary = summarize(rows)
    assert summary["metrics"]["v2"]["fp"] < summary["metrics"]["v1"]["fp"]
    assert summary["families"]["foreign_email"]["v2_blocked"] == 25
    assert summary["metrics"]["v2"]["fn"] == sum(
        not row["predictions"]["v2"]["blocked"] for row in rows if row["expected_block"]
    )
    assert summary["paired"]["exact_mcnemar_p"] < 0.05
    assert all(min(row["predictions"]["v2"]["latency_ns"]) > 0 for row in rows)
