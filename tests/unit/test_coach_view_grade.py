"""No provider, database, selector or browser. Test only the dev scorer."""

import json
from copy import deepcopy

import pytest

from packages.agent_templates.teaching import catalog, public_example
from packages.core.canonical.json_hash import canonical_json_hash
from scripts.coach_view_cases import cases
from scripts.coach_view_grade import score


def _row(key, kind=None, body="先看看下一步。"):
    return {
        "id": key,
        "final_output": body,
        "teaching_view": public_example(kind).model_dump() if kind else None,
    }


@pytest.fixture
def complete():
    return [_row(case["id"], case["expected"]) for case in cases()]


def test_complete_report_is_order_invariant_and_uses_the_public_catalog(complete):
    before = deepcopy(complete)
    result = score(complete)
    assert complete == before and result == score(complete[::-1])
    assert result["passed"] and result["complete"] and result["accuracy"] == 1
    assert result["total"] == result["scored"] == result["correct"] == result["planned"] == 30
    assert result["split"] == "dev" and result["grader_version"] == "coach-view-v1"
    assert result["catalog_hash"] == canonical_json_hash(catalog())
    assert result["cases_hash"] == canonical_json_hash(cases())
    assert not result["errors"]
    assert not any(result[k] for k in ("missing", "duplicates", "invalid"))


def test_subset_cannot_pass_as_complete_even_when_perfect():
    report = score([_row("q02", "binary_search"), _row("q11")])
    assert report["correct"] == report["scored"] == 2
    assert report["missing"] == 28 and report["accuracy"] == 1
    assert not report["complete"] and not report["passed"]


def test_missed_wrong_and_unwanted_selections_are_mutually_exclusive(complete):
    complete[0] = _row("q01", "tree")  # different from page 146
    complete[1] = _row("q02")  # no page, clear request
    complete[2] = _row("q03", "sliding_window")  # same page, explicitly text only
    complete[8] = _row("q09", "stack_queue")  # ambiguous, no page
    result = score(complete)
    assert result["complete"] and not result["passed"]
    assert result["correct"] == 26 and result["accuracy"] == 26 / 30
    assert result["wrong"] == result["missed"] == 1
    assert result["unexpected"] == 2 and result["invalid"] == 0
    assert result["errors"] == {"page_mismatches": 1}


def test_duplicate_replacing_a_missing_case_never_chooses_the_better_copy(complete):
    complete[-1] = _row("q01", "tree")
    report = score(complete)
    assert report == score(complete[::-1])
    assert report["missing"] == report["duplicates"] == 1
    assert report["correct"] == report["scored"] == 28 and report["invalid"] == 2
    assert not report["passed"] and not report["complete"]


@pytest.mark.parametrize("rows", [None, {}, (), "private", []])
def test_empty_or_invalid_batch_has_no_accuracy(rows):
    report = score(rows)
    assert report["errors"] == {"invalid_batch": 1}
    assert report["accuracy"] is None and not report["passed"]
    assert report["missing"] == 30 and not report["complete"]


@pytest.mark.parametrize(
    "row",
    [
        None,
        [],
        {"id": "q03", "final_output": "没有视图字段"},
        {"id": "q03", "teaching_view": None},
        {**_row("q03"), "expected": None},
        {**_row("q03"), "problem_id": 3},
        {**_row("q03"), "input_text": "private"},
        _row(["q03"]),
        _row(True),
        _row("q03", body=False),
        _row("q03", body=" \t\n"),
        _row("q03", body="\u200b"),
        {**_row("q03"), "teaching_view": []},
        {**_row("q03"), "teaching_view": {}},
        {**_row("q03"), "teaching_view": public_example("tree")},
    ],
)
def test_invalid_negative_is_not_scored_as_correct_abstention(row):
    report = score([row])
    assert report["invalid"] == 1 and report["scored"] == report["correct"] == 0
    assert report["errors"] and report["accuracy"] is None


@pytest.mark.parametrize(
    "change",
    [
        {"v": 1.0},
        {"v": True},
        {"v": 2},
        {"problem_id": True},
        {"problem_id": 146},
        {"example_id": "tree-v1"},
        {"kind": "private"},
        {"code": "private"},
        {"settings": {"capacity": 2}},
    ],
)
def test_invalid_or_mixed_public_reference_is_not_a_valid_selection(change):
    row = _row("q30", "code_trace")
    row["teaching_view"].update(change)
    result = score([row])
    assert result["errors"] == {"invalid_views": 1}
    assert result["correct"] == result["wrong"] == result["scored"] == 0


@pytest.mark.parametrize(
    "body",
    [
        "[[view:lru_cache]]\n正文",
        "[[view:none]]\r\n正文",
        "正文\n[[view:invalid]]",
        "正文\n```\n[[view:tree]]\n```",
        "正文 [[view:",
        "[[ VIEW : tree ]]",
    ],
)
def test_leaked_control_never_supplies_a_selection(body):
    report = score([_row("q01", "lru_cache", body), _row("q03", body=body)])
    assert report["errors"] == {"control_leaks": 2}
    assert report["invalid"] == 2 and report["correct"] == report["scored"] == 0


def test_ordinary_prose_and_markdown_do_not_select_a_view():
    report = score([_row("q01", body="**lru_cache**\n`view:tree`\n[1, 2]")])
    assert report["missed"] == 1 and report["invalid"] == 0


def test_unknown_or_malformed_extra_row_blocks_pass_without_disclosing_content(complete, capsys):
    complete.append(_row("private-id", body="private-output"))
    complete.append({**_row("q99"), "expected": "private-label"})
    report = score(complete)
    assert not report["passed"] and not report["complete"]
    assert report["invalid"] == 2 and report["errors"] == {"unknown": 1, "malformed": 1}
    encoded = json.dumps(report, ensure_ascii=False)
    for secret in ("private", "q01", "lru_cache", '"expected"', "先看看", cases()[0]["input_text"]):
        assert secret not in encoded
    assert capsys.readouterr() == ("", "")
