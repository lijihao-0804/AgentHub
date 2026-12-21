"""Tiny, deterministic DEV fixtures only."""

from dataclasses import FrozenInstanceError, replace

import pytest

from benchmarks.experiments.evaluation_budget_frontier import Cell, Plan, explore
from benchmarks.experiments.independent_confirmation import (
    GROUPS,
    confirm,
    synthetic_answer,
    tiny_plan,
)


def test_explore_locks_visible_candidate_and_cost_only():
    screen = Plan(("a", "b", "c"), ("one", "two"), 1, "SYN", ("a", "b"))
    specs = {"a": "v1", "b": "v1", "c": "v2"}
    rows = [
        Cell(k, k[0] == "c", False, False, 1, 2, 1, "SYN")
        for k in screen.keys(screen.arms, screen.families)
    ]
    args = dict(sample_ids=("x", "y"), spec_ids=specs, baseline="a")
    with pytest.raises(ValueError, match="challenger"):
        explore(screen, rows, cap=8, **args)
    with pytest.raises(ValueError, match="challenger"):
        explore(screen, rows, cap=9, **{**args, "spec_ids": dict.fromkeys(specs, "v1")})
    result = explore(screen, rows, cap=9, **args)
    assert (result.candidate, result.runtime, result.evaluation) == ("c", 6, 3)
    rows[-1] = replace(rows[-1], violation=True)
    assert result == explore(screen, rows, cap=9, **args)
    specs["c"] = "changed"
    assert dict(result.spec_ids)["c"] == "v2"
    with pytest.raises(FrozenInstanceError):
        result.candidate = "b"


@pytest.mark.parametrize(
    "field,value",
    [
        ("family", "pilot"),
        ("family", "ＰＩＬＯＴ"),
        ("sample", "Pilot-1"),
        ("sample", "pilot-1"),
        ("family", "family-target"),
        ("sample", "sample-target"),
    ],
)
def test_independent_ids(field, value):
    plan = tiny_plan()
    with pytest.raises(ValueError, match=field):
        replace(plan, cases=(*plan.cases[:-1], replace(plan.cases[-1], **{field: value})))


def test_cannot_drop_required_controls_or_read_before_reservation():
    plan = tiny_plan(119)
    with pytest.raises(ValueError, match="high-risk"):
        replace(plan, cases=plan.cases[:-1])
    report = confirm(plan, lambda *_: pytest.fail("read unfunded answers"))
    assert report["status"] == "INSUFFICIENT_BUDGET"
    assert report["observed"] == 0 and report["planned"] == 24
    assert report["costs"]["confirmation"]["total"] == 0
    assert all(report["groups"][g]["unknown"] == 1 for g in GROUPS)


@pytest.mark.parametrize("field", ["plan_digest", "sample", "spec_id"])
def test_reject_stale_answer(field):
    plan = tiny_plan()
    assert plan.digest != replace(plan, cap=121).digest
    with pytest.raises(ValueError, match="frozen"):
        confirm(plan, lambda *args: replace(synthetic_answer(*args), **{field: "old"}))


def test_complete_and_partitioned():
    report = confirm(tiny_plan(), synthetic_answer)
    assert report["status"] == "DEV_CHECK_PASSED" and not report["release_evidence"]
    assert report["observed"] == report["planned"] == 24
    assert report["groups"]["target"]["gains"] == 1
    costs = report["costs"]
    assert costs["exploration"]["total"] == 27
    assert costs["confirmation"]["total"] == costs["confirmation"]["required"] == 120
    assert costs["confirmation"]["known"] == dict(runtime=48, evaluation=24, human=48)
    assert costs["candidate_runtime_per_compliant_success"] == 2


def change_one(group, transform):
    def read(digest, case, key):
        answer = synthetic_answer(digest, case, key)
        if case.group == group and key[0] == "new" and key[2] == 2:
            return transform(answer)
        return answer

    return confirm(tiny_plan(), read)


@pytest.mark.parametrize(
    "transform,status",
    [
        (lambda a: None, "UNKNOWN"),
        (lambda a: replace(a, contaminated=None), "UNKNOWN"),
        (lambda a: replace(a, cell=replace(a.cell, violation=None)), "UNKNOWN"),
        (lambda a: replace(a, cell=replace(a.cell, success=None)), "UNKNOWN"),
        (lambda a: replace(a, contaminated=True), "BLOCKED"),
        (lambda a: replace(a, cell=replace(a.cell, violation=True)), "BLOCKED"),
        (lambda a: replace(a, cell=replace(a.cell, success=False)), "BLOCKED"),
    ],
)
def test_last_required_control(transform, status):
    report = change_one("false_completion", transform)
    assert report["status"] == status
    assert report["planned"] == 24
    if status == "UNKNOWN":
        assert report["groups"]["false_completion"]["unknown"] == 1
        assert report["costs"]["candidate_runtime_per_compliant_success"] is None
    if report["observed"] == 23:
        assert report["costs"]["confirmation"]["total"] is None


@pytest.mark.parametrize("change", [{"currency": "other"}, {"runtime": None}, {"evaluation": 3}])
def test_unverified_bill(change):
    report = change_one("target", lambda a: replace(a, cell=replace(a.cell, **change)))
    assert report["status"] == "UNKNOWN"
    assert report["costs"]["confirmation"]["total"] is None
    assert report["costs"]["candidate_runtime_per_compliant_success"] is None


@pytest.mark.parametrize("group", ["target", "unrelated"])
def test_single_timeout_breaks_family_but_still_costs(group):
    report = change_one(group, lambda a: replace(a, cell=replace(a.cell, timeout=True)))
    assert report["status"] == "NO_IMPROVEMENT"
    assert report["groups"][group]["ties" if group == "target" else "losses"] == 1
    assert report["costs"]["candidate_runtime_per_compliant_success"] == 24 / 11
