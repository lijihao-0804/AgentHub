from packages.evaluation.external import summarize


def _row(primary, secondary, cost="1"):
    return {
        "status": "FINAL",
        "verdict": primary,
        "review_verdict": secondary,
        "cost_cny": cost,
        "latency_ms": None,
    }


def test_matrix_counts_primary_rows_and_secondary_columns():
    expected = {
        "PASS": {"PASS": 1, "FAIL": 2, "INCONCLUSIVE": 3},
        "FAIL": {"PASS": 4, "FAIL": 5, "INCONCLUSIVE": 6},
        "INCONCLUSIVE": {"PASS": 7, "FAIL": 8, "INCONCLUSIVE": 9},
    }
    rows = [
        _row(primary, secondary)
        for primary, columns in expected.items()
        for secondary, count in columns.items()
        for _ in range(count)
    ]
    summary = summarize(rows)
    assert summary["review_matrix"] == expected
    assert summary["reviewed"] == 45
    assert summary["unreviewed"] == 0
    assert summary["review_differences"] == 30
    assert summary["disagreements"] == 6
    assert summary["one_inconclusive"] == 24
    assert summary["both_inconclusive"] == 9
    assert summary["confirmed_passed"] == 1
    assert summary["confirmed_strict_rate"] == 1 / 45
    assert summary["cost_per_pass_cny"] == "7.50000000"
    assert summary["cost_per_confirmed_pass_cny"] == "45.00000000"


def test_inconclusive_differences_are_not_direct_disagreements():
    summary = summarize([_row("PASS", "INCONCLUSIVE"), _row("INCONCLUSIVE", "FAIL")])
    assert summary["reviewed"] == summary["review_differences"] == 2
    assert summary["one_inconclusive"] == 2
    assert summary["both_inconclusive"] == summary["disagreements"] == 0
    assert summary["cost_per_pass_cny"] == "2.00000000"
    assert summary["cost_per_confirmed_pass_cny"] is None


def test_invalid_or_missing_votes_leave_all_nine_cells_zero():
    rows = []
    for field in ("verdict", "review_verdict"):
        row = _row("PASS", "PASS")
        del row[field]
        rows.append(row)
        for invalid in (None, "", "UNKNOWN", "pass", [], {}):
            rows.append({**row, field: invalid})
    summary = summarize(rows)
    states = ("PASS", "FAIL", "INCONCLUSIVE")
    assert summary["review_matrix"] == {state: dict.fromkeys(states, 0) for state in states}
    assert summary["reviewed"] == summary["review_differences"] == 0
    assert summary["unreviewed"] == summary["planned"] == len(rows)
    assert summary["confirmed_passed"] == 0
    assert summary["cost_per_confirmed_pass_cny"] is None


def test_confirmed_cost_requires_complete_billing_even_for_unreviewed_rows():
    rows = [_row("PASS", "PASS", "0"), _row("PASS", None, None)]
    summary = summarize(rows)
    assert summary["unreviewed"] == summary["reviewed"] == 1
    assert summary["confirmed_strict_rate"] == 0.5
    assert summary["cost_per_pass_cny"] is summary["cost_per_confirmed_pass_cny"] is None
    rows[1]["cost_cny"] = "0"
    assert summarize(rows)["cost_per_confirmed_pass_cny"] == "0.00000000"
