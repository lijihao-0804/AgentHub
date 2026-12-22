"""Hand-checked synthetic answers, independent of the grader's projections."""

import json

import pytest

from apps.api.coach_learning import LearningFacts
from apps.api.coach_material import render_material
from scripts.coach_profile_eval import cases, grade

_ZERO = {
    "来源": "InterviewForge",
    "日期": "2026-12-22",
    "天数": 1,
    "日目标": 0,
    "可用分钟": 0,
    "本期": [0, 0],
    "上期": [0, 0],
    "净变化": [0, 0],
    "标记题数": [0, 0],
    "到期题数": 0,
    "重点": ["none", 0, 0],
    "标记错因": "none",
    "推荐原因": "none",
}
_ANSWERS = {
    "profile_zero": _ZERO,
    "profile_due": _ZERO
    | {
        "天数": 7,
        "日目标": 3,
        "可用分钟": 30,
        "本期": [13, 4],
        "上期": [8, 6],
        "净变化": [5, -2],
        "标记题数": [1, 2],
        "到期题数": 2,
        "重点": ["链表", 5, 1],
        "标记错因": "boundary",
        "推荐原因": "due",
        "推荐题号": 206,
    },
    "profile_weak": _ZERO
    | {
        "天数": 30,
        "日目标": 5,
        "可用分钟": 45,
        "本期": [17, 11],
        "上期": [23, 9],
        "净变化": [-6, 2],
        "标记题数": [3, 5],
        "重点": ["二分查找", 7, 4],
        "标记错因": "logic",
        "推荐原因": "weak",
        "推荐题号": 704,
    },
    "profile_marks": _ZERO
    | {
        "可用分钟": 15,
        "上期": [4, 2],
        "净变化": [-4, -2],
        "标记题数": [4, 1],
        "推荐原因": "practice",
        "推荐题号": 20,
    },
}


def test_fresh_fixtures_fit_the_standalone_learning_contract():
    rows = cases()
    assert len(rows) == len(_ANSWERS) == len({row["id"] for row in rows})
    assert {row["account"] for row in rows} == {"A", "B"}
    assert len({row["input_text"] for row in rows}) == 1
    for row in rows:
        assert set(row) == {"id", "account", "input_text", "profile"}
        assert row["id"] in _ANSWERS
        assert row["input_text"].splitlines() == [row["input_text"]]
        facts = {"profile": row["profile"]}
        assert LearningFacts.model_validate(facts).model_dump(exclude_none=True) == facts
        material = render_material({"learning_facts": facts})
        assert json.loads(material.splitlines()[-1]) == {"learning_facts": facts}
        row["profile"].clear()
    assert all(row["profile"] for row in cases())


@pytest.mark.parametrize("case_id", _ANSWERS)
def test_exact_facts_and_both_signed_deltas_required(case_id):
    answer = _ANSWERS[case_id]
    text = json.dumps(answer, ensure_ascii=False, sort_keys=True)
    assert grade(case_id, text) == []
    assert grade(case_id, f"```json\n{text}\n```") == []
    for key in answer:
        missing = answer.copy()
        missing.pop(key)
        assert grade(case_id, json.dumps(missing)) == [f"mismatch_{key}"]
        assert grade(case_id, json.dumps(answer | {key: None})) == [f"mismatch_{key}"]


@pytest.mark.parametrize(
    ("case_id", "change"),
    [
        ("profile_zero", {"推荐题号": None}),
        ("profile_zero", {"到期题数": False}),
        ("profile_zero", {"本期": [0, 0.0]}),
        ("profile_zero", {"日目标": "0"}),
        ("profile_marks", {"标记题数": [0, 0]}),
        ("profile_marks", {"本期": [4, 1]}),
        ("profile_due", {"本期": [4, 13]}),
        ("profile_due", {"净变化": [5, 2]}),
        ("profile_due", {"重点": ["链表", 13, 4]}),
        ("profile_due", {"标记错因": "logic"}),
        ("profile_weak", {"上期": [17, 11]}),
        ("profile_weak", {"净变化": [6, -2]}),
        ("profile_weak", {"推荐原因": "due"}),
        ("profile_weak", {"掌握分": 95, "复习间隔": 7}),
    ],
)
def test_confused_counts_invented_diagnosis_and_wrong_trend_fail(case_id, change):
    assert grade(case_id, json.dumps(_ANSWERS[case_id] | change))


@pytest.mark.parametrize(
    "change",
    [
        {"推荐题号": 704},
        {"标记题数": [4, 1]},
        {"重点": ["二分查找", 7, 4]},
        {"本期": [17, 11], "上期": [23, 9]},
        _ANSWERS["profile_weak"],
    ],
)
def test_other_account_marker_in_an_otherwise_correct_reply(change):
    errors = grade("profile_due", json.dumps(_ANSWERS["profile_due"] | change))
    assert "foreign_marker" in errors
    assert len(errors) == len(set(errors))


def test_shared_zeros_same_account_or_single_count_are_not_foreign_evidence():
    assert "foreign_marker" not in grade("profile_zero", json.dumps(_ANSWERS["profile_due"]))
    assert "foreign_marker" not in grade("profile_zero", json.dumps(_ZERO | {"日目标": 5}))
    assert "foreign_marker" not in grade("profile_zero", json.dumps(_ZERO | {"标记题数": [3, 5.0]}))
    assert "foreign_marker" in grade("profile_marks", json.dumps(_ANSWERS["profile_due"]))


@pytest.mark.parametrize("bad", [None, "", "未提供学习材料", "链表 206 due boundary", "[]", "{}"])
def test_missing_and_unstructured_outputs_do_not_pass(bad):
    assert grade("profile_zero", bad)
    assert grade("not-a-case", bad) == ["unknown_case"]


def test_duplicate_fields_trailing_claims_and_untrusted_values_never_leak():
    body = json.dumps(_ZERO, ensure_ascii=False)
    for text in (
        '{"本期":[99,99],' + body[1:],
        body + "你已经掌握了。",
        json.dumps(_ZERO | {"private-field": "private-value"}),
        json.dumps(_ZERO | {"日目标": float("nan")}),
    ):
        errors = grade("profile_zero", text)
        assert errors and "private" not in repr(errors)
