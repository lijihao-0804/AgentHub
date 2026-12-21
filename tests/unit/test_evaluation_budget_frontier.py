"""Synthetic DEV budget masking and denominator regressions."""

from dataclasses import replace
from fractions import Fraction

import pytest

from benchmarks.experiments.evaluation_budget_frontier import (
    Cell,
    Plan,
    frontier,
    replay,
    score,
    study,
    swap_placebo,
    synthetic,
    validate,
)


def tiny():
    plan = Plan(("A", "B"), ("x", "y"), 2, "SYN", ("A", "B"))
    rows = [
        Cell(k, True, False, False, 1, 3, 2, "SYN") for k in plan.keys(plan.arms, plan.families)
    ]
    return plan, rows


@pytest.mark.parametrize(
    "change",
    [
        {"currency": "other"},
        {"runtime": None},
        {"evaluation": -1},
        {"runtime": 1.2},
        {"success": None},
        {"timeout": 1},
        {"violation": None},
        {"key": ("A", "x", 2)},
    ],
)
def test_invalid_cells(change):
    plan, rows = tiny()
    rows[0] = replace(rows[0], **change)
    with pytest.raises(ValueError):
        replay(plan, rows, 0, "uniform", 100)


def test_plan_before_masking():
    plan, rows = tiny()
    for bad in [rows[:4], rows[:-1] + rows[:1], rows + rows[:1]]:
        with pytest.raises(ValueError):
            replay(plan, bad, 1, "staged", 0)
    with pytest.raises(ValueError):
        replace(plan, families=("x", "x"))
    with pytest.raises(ValueError):
        replay(plan, rows, 0, "uniform", 101)


def test_atomic_budget_and_full_denominator():
    plan, rows = tiny()
    empty = replay(plan, rows, 0, "uniform", 49)
    assert empty.spent == empty.observed == 0
    assert empty.precision is None and empty.recall == 0
    half = replay(plan, rows, 0, "uniform", 50)
    assert half.planned == 8 and half.observed == 4
    assert half.spent == half.cap == 20
    assert half.reliable_counts == half.coverage == {"A": 1, "B": 1}
    assert half.selected == ("A", "B")
    rows[0] = replace(rows[0], evaluation=200)
    assert replay(plan, rows, 0, "uniform", 50).spent == 0
    assert replay(plan, rows, 1, "uniform", 50).spent == 20
    assert half.planned_reliability_bounds == {"A": (0.5, 1.0), "B": (0.5, 1.0)}


def test_timeout_and_failed_attempts_still_cost():
    plan, rows = tiny()
    rows[0] = replace(rows[0], timeout=True, elapsed_ms=2000)
    rows[1] = replace(rows[1], success=False)
    rows[2] = replace(rows[2], violation=True)
    matrix = validate(plan, rows)
    a = score(plan, matrix, "A", plan.families)
    assert a.reliable == 1 and a.timeouts == 1 and a.p95_ms == 2000
    assert a.cost == Fraction(12, 2)
    assert replay(plan, rows, 0, "uniform", 100).selected == ("A",)
    no_success = [replace(r, success=False) for r in rows]
    assert score(plan, validate(plan, no_success), "A", plan.families).cost is None
    result = replay(plan, no_success, 0, "uniform", 100)
    assert result.recall is result.precision is None and not result.selected
    assert not frontier({})


@pytest.mark.parametrize("policy", ["uniform", "staged"])
def test_masked_outcomes_cannot_drive_selection(policy):
    plan, rows = synthetic()
    from random import Random

    order = list(plan.families)
    Random(4).shuffle(order)
    original = replay(plan, rows, 4, policy, 30)
    hidden = [
        replace(r, success=not r.success, violation=True)
        if order.index(r.key[1]) >= original.coverage[r.key[0]]
        else r
        for r in rows
    ]
    assert original.observed < original.planned
    changed = replay(plan, reversed(hidden), 4, policy, 30)
    assert changed.coverage == original.coverage
    assert changed.selected == original.selected
    assert changed.reliable_counts == original.reliable_counts
    assert changed.spent == original.spent


def test_whole_family_label_swaps_are_reversible():
    plan, rows = synthetic()
    swapped = swap_placebo(plan, rows, 1)
    assert swapped != rows and swap_placebo(plan, swapped, 1) == rows
    validate(plan, swapped)
    for family in plan.families:
        group = [s.key[0] for r, s in zip(rows, swapped, strict=True) if r.key[:2] == ("A", family)]
        assert len(set(group)) == 1


def test_full_synthetic_study():
    report = study()
    assert report["scope"] == "SYNTHETIC_DEV_ONLY"
    assert len(report["runs"]) == 120
    assert len(report["null_trials"]) == 20
    for result in [report["confirmation"], *report["null_trials"]]:
        if result is not None:
            for group in ("target", "control"):
                s = result[group]
                assert s["delta"] == pytest.approx((s["gains"] - s["losses"]) / 30)
                assert s["interval"][0] <= s["interval"][1]
                assert s["spend"] > 0
    assert "H" not in report["reference"]
    for seed in range(20):
        for policy in ("uniform", "staged"):
            previous = 0
            for pct in (30, 60, 100):
                row = report["runs"][f"{policy}-{pct}-{seed}"]
                assert previous <= row["spent"] <= row["cap"]
                assert row["planned"] == 720
                assert row["observed"] == 3 * sum(row["coverage"].values())
                assert all(row["coverage"][a] == row["paired_families"] for a in row["eligible"])
                assert all(row["reliable_counts"][a] <= n for a, n in row["coverage"].items())
                previous = row["spent"]
            assert row["observed"] == 720 and row["spent"] == row["cap"]
            assert row["precision"] == row["recall"] == 1
            assert sorted(row["selected"]) == report["reference"]
