"""Exercise bound follow-ups through real material parsing with synthetic drafts."""

import pytest

from packages.core import project_binding as binding
from packages.core.project_material import cited_probe, interview_evidence, parse_material

ARCHIVE = "归档服务：目标落盘量为8份，耗时为2秒"
COUNT = "归档服务落盘量为8份"
TIME = "归档服务耗时为2秒"
MAP = "制图管线：目标出图量为12份，耗时为3秒"
OUTPUT = "制图管线出图量为12份"
ELAPSED = "制图管线耗时为3秒"


def _evidence(*notes, header=ARCHIVE):
    raw = "".join(f"【S{i}】团队：{fact}" for i, fact in enumerate((header, *notes), 1))
    sources = parse_material(raw)
    evidence = interview_evidence(sources, strategy="bound")
    assert evidence.bound and evidence.sources == sources
    assert evidence.measurements is not None
    return evidence


def _focus(evidence, draft):
    focus = binding.next_focus(evidence.measurements, draft)
    assert focus.question() in cited_probe(evidence, draft)
    return focus


@pytest.mark.parametrize(
    ("notes", "draft"),
    [
        pytest.param(("本次实测2秒",), "X,0", id="no-count"),
        pytest.param((COUNT, TIME), "X,2", id="single-count"),
        pytest.param((COUNT, COUNT, TIME), "X,3", id="duplicate-count"),
        pytest.param((COUNT, TIME, "归档服务耗时为2000毫秒"), "1,X", id="equal-units"),
        pytest.param((COUNT, "归档服务落盘量为7份，记录作废"), "X,0", id="voided"),
        pytest.param((COUNT, "归档服务输入7份"), "X,0", id="input-and-output"),
        pytest.param((COUNT, "上批，落盘量为7份"), "X,0", id="older-batch"),
        pytest.param((COUNT, "其他工程，最终落盘量为7份"), "X,0", id="other-project"),
        pytest.param((COUNT, "归档服务落盘量为7份 左右"), "X,0", id="estimate"),
        pytest.param((COUNT, "归档服务落盘量为7份", TIME), "0,X", id="wrong-field"),
    ],
)
def test_x_requires_distinct_comparable_observations_for_that_field(notes, draft):
    evidence = _evidence(*notes)
    assert _focus(evidence, draft).goal in {"clarify", "check"}
    result = binding.resolve(evidence.measurements, draft)
    assert result is None or "X" not in result


@pytest.mark.parametrize(
    "note",
    [
        pytest.param("其他工程，最终落盘量为8份", id="project-prefix"),
        pytest.param("上批，落盘量为8份", id="batch-prefix"),
        pytest.param(COUNT + " 左右", id="spaced-estimate"),
        pytest.param(COUNT + "左右", id="adjacent-estimate"),
        pytest.param("归档服务输入8份", id="upstream-input"),
    ],
)
def test_matching_number_and_unit_do_not_establish_scope(note):
    evidence = _evidence(note, TIME)
    brief = evidence.measurements
    # If retained for display, the literal must still fail the field guard.
    allowed = any(
        binding._allowed(brief, ref, 0)
        for ref in binding.positions(brief)
        if ref.note == 0 and ref.values[0] is not None
    )
    goal = _focus(evidence, "1,2").goal
    assert (allowed, goal) in {(False, "clarify"), (False, "check")}


@pytest.mark.parametrize(
    "other", ["归档服务落盘量实测7份", "归档服务落盘量为7份"], ids=["measured", "explicit"]
)
def test_cannot_cherry_pick_a_direct_measurement_in_conflict(other):
    evidence = _evidence(COUNT, other, TIME)
    brief = evidence.measurements
    allowed = [
        ref.note
        for ref in binding.positions(brief)
        if ref.values[0] is not None and binding._allowed(brief, ref, 0)
    ]
    for draft in ("1,3", "2,3"):
        goal = _focus(evidence, draft).goal
        assert not allowed and goal in {"clarify", "reconcile"}, (allowed, goal)
        assert binding.resolve(brief, draft) != ("Y", "Y")


def test_same_unit_input_cannot_replace_missing_output_even_when_it_matches_target():
    evidence = _evidence("制图管线输入12份，出图量尚未统计", ELAPSED, header=MAP)
    assert _focus(evidence, "1,2").goal in {"clarify", "check"}


def test_only_completed_output_can_be_compared_when_input_matches_target():
    evidence = _evidence("制图管线输入12份，最终出图量为9份", ELAPSED, header=MAP)
    assert _focus(evidence, "1,3").goal in {"clarify", "check"}
    assert binding.resolve(evidence.measurements, "2,3") == ("N", "Y")
    assert _focus(evidence, "2,3").goal == "compare"


def test_exact_in_scope_output_after_input_can_advance_to_audit():
    evidence = _evidence("制图管线输入17份，最终出图量为12份", "耗时为3000毫秒", header=MAP)
    assert binding.resolve(evidence.measurements, "2,3") == ("Y", "Y")
    assert _focus(evidence, "2,3").goal == "audit"


@pytest.mark.parametrize(
    ("notes", "draft", "item"),
    [
        ((OUTPUT, "制图管线出图量为11份", ELAPSED), "X,3", 0),
        ((OUTPUT, ELAPSED, "制图管线耗时为2999毫秒"), "1,X", 1),
    ],
)
def test_real_conflict_reconciles_only_the_disputed_field(notes, draft, item):
    evidence = _evidence(*notes, header=MAP)
    focus = _focus(evidence, draft)
    assert (focus.goal, focus.item) == ("reconcile", item)
