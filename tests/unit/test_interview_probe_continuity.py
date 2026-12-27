"""Counterfactuals for the offline routing experiment, not a new quality rubric."""

from uuid import UUID

import pytest

from packages.core.project_material import ProjectClaim, audit_project_target
from scripts.business_interview import project_turn
from scripts.interview_probe_audit import _observe
from scripts.interview_probe_continuity import (
    _TRANSFER,
    _goal,
    _pending,
    _route,
    _scenarios,
    run,
    summary,
)


def _visible(brief):
    return _observe(project_turn("C", brief, run_id=UUID(int=77))).visible


def test_three_round_routes_and_known_repeat_failures():
    results = run()
    totals = summary(results)
    assert [totals[key]["PASS"] for key in ("rotate", "last", "active")] == [4, 12, 20]
    assert totals["active"]["gap_hits"] == 84
    assert totals["active"]["repeat_turns"] == 12
    assert results["still_open"]["active"]["FAIL"] == 4
    assert results["forecast_only"]["active"]["FAIL"] == 4
    assert results["two_records"]["active"]["PASS"] == 4
    assert results["two_records"]["last"]["UNKNOWN"] == 4


def test_same_latest_answer_does_not_erase_prior_discrepancy():
    initial = "【S1】团队：清单复核，期望总笔数为16笔，销账数为13笔，挂账数为3笔。"
    latest = "【S4】团队：清单复核销账数为13笔。"
    a, b = (_visible(initial + f"【S6】团队：清单复核总笔数为{n}笔。" + latest) for n in (16, 15))
    assert a[-1] == b[-1]
    assert _route(a, "last", 2) == _route(b, "last", 2)
    assert _pending(_goal(a[0]), a[1:]) == (2, "verify")
    assert _pending(_goal(b[0]), b[1:]) == (0, "discrepancy")
    assert _route(a, "active", 2) != _route(b, "active", 2)


def test_correction_changes_the_active_records_not_just_the_question():
    initial = "【S1】团队：纸卷复验，断言卷数为14件，留样量为3件，放行量为11件。"
    before = initial + "【S2】团队：纸卷复验卷数为15件。"
    revised = _visible(before + "【S3】团队：更正为纸卷复验卷数为14件。")
    independent = _visible(before + "【S3】团队：纸卷复验卷数为14件。")
    assert [s.label for s in revised] == ["S1", "S3"]
    assert [s.label for s in independent] == ["S1", "S2", "S3"]
    assert _pending(_goal(revised[0]), revised[1:]) == (1, "verify")
    assert _pending(_goal(independent[0]), independent[1:]) == (0, "reconcile")


def test_missing_or_exhausted_goal_does_not_generate_a_claim():
    assert not _route(_visible("【S3】团队：做过验收。"), "active", 0)
    done = _visible("【S3】团队：物资配送，断言领用量为18份。【S5】团队：物资配送领用量为18份。")
    assert not _route(done, "active", 1)


@pytest.mark.parametrize("example", _TRANSFER)
def test_narrative_failure_localizes_to_value_confirmation(example):
    direct, prose = (
        {name: briefs for name, briefs, _ in _scenarios(*example, form=form)}
        for form in ("alternate", "narrative")
    )
    for name, briefs in direct.items():
        for left, right in zip(briefs, prose[name], strict=True):
            a, b = _visible(left), _visible(right)
            assert [s.label for s in a] == [s.label for s in b]
            assert a[0] == b[0]
    checks = []
    for scenarios in (direct, prose):
        root, observation = _visible(scenarios["ordered"][1])
        goal = _goal(root)
        report = audit_project_target(
            (observation,),
            goal.target,
            budget_bytes=12800,
            claims=tuple(ProjectClaim(observation.label, "团队", v) for v in goal.values),
        )
        field = report["fields"][0]
        assert field["budget_complete"] and field["citation"] and field["ownership"]
        assert field["status"] == "recorded"
        checks.append(field["value"])
    assert checks == [True, None]


def test_transfer_is_not_free_form_continuity():
    assert summary(run("alternate"))["active"]["PASS"] == 10
    assert summary(run("narrative"))["active"]["FAIL"] == 14
