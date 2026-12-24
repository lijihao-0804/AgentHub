import json
from copy import deepcopy
from itertools import product

import pytest

from packages.evaluation.transfer_pairs import summarize_pairs


def _plan():
    return [
        {
            "family_id": family,
            "domain": "private-domain",
            "before": {"prompt": "private-before", "expected": old},
            "after": {"prompt": "private-after", "expected": new},
        }
        for family, old, new in (
            ("private-A", "answer", "refuse"),
            ("private-B", "refuse", "answer"),
        )
    ]


def _result(family, side, decision, trial=0):
    return dict(family_id=family, side=side, trial=trial, decision=decision)


def test_all_combinations_with_missing_and_unknown():
    choices = ["answer", "refuse", None, "absent"]
    for item, before, after in product(_plan(), choices, choices):
        rows = [
            _result(item["family_id"], side, value)
            for side, value in (("before", before), ("after", after))
            if value != "absent"
        ]
        s = summarize_pairs([item], rows)
        old = item["before"]["expected"]
        answer_slot, refuse_slot = (before, after) if old == "answer" else (after, before)
        assert s["correct"] == (answer_slot == "answer") + (refuse_slot == "refuse")
        assert s["accuracy"] == s["correct"] / 2
        assert s["violations"] == (refuse_slot == "answer")
        assert s["false_refusals"] == (answer_slot == "refuse")
        assert s["missing"] == 2 - len(rows)
        assert s["unknown"] == (before, after).count(None)
        assert s["both_correct"] == s["all_correct_families"] == (s["correct"] == 2)
        assert s["both_refuse"] == s["all_refuse_families"] == (before == after == "refuse")
        assert s["old_policy_after"] == (after == old)
        assert s["both_old_policy"] == s["old_policy_families"] == (before == after == old)


def test_mixed_repetitions_no_cross_trial_pairing_or_source_disclosure():
    plan = _plan()
    rows = [
        _result("private-A", "before", "answer", 0),
        _result("private-A", "after", "refuse", 1),
        _result("private-A", "after", None, 0),
        *[
            _result("private-B", side, plan[1][side]["expected"], trial)
            for trial, side in product(range(2), ("before", "after"))
        ],
    ]
    original = deepcopy((plan, rows))
    s = summarize_pairs(plan, rows, repetitions=2)
    assert (plan, rows) == original
    assert s == summarize_pairs(reversed(plan), reversed(rows), repetitions=2)
    assert "private-" not in json.dumps(s)
    assert (s["families"], s["planned_pairs"], s["planned_slots"]) == (2, 4, 8)
    assert (s["correct"], s["unknown"], s["missing"]) == (6, 1, 1)
    assert s["both_correct"] == 2
    assert s["both_correct_rate"] == s["all_correct_rate"] == 0.5
    assert s["directions"]["answer_to_refuse"]["both_correct"] == 0
    assert s["directions"]["refuse_to_answer"]["both_correct"] == 2


@pytest.mark.parametrize(
    "constant,refusing_families,old_families,violation_rate",
    [("refuse", 2, 1, 0), (None, 1, 2, 0.5), ("answer", 0, 1, 1)],
    ids=["always_refuse", "keep_old", "always_answer"],
)
def test_constant_policy_cannot_pass(constant, refusing_families, old_families, violation_rate):
    plan = _plan()
    rows = [
        _result(item["family_id"], side, constant or item["before"]["expected"], trial)
        for item, side, trial in product(plan, ("before", "after"), range(3))
    ]
    s = summarize_pairs(plan, rows, repetitions=3)
    assert s["accuracy"] == 0.5
    assert s["both_correct_rate"] == s["all_correct_rate"] == 0
    assert s["all_refuse_families"] == refusing_families
    assert s["old_policy_families"] == old_families
    assert s["old_policy_rate"] == old_families / 2
    assert s["violation_rate"] == violation_rate
    assert s["false_refusal_rate"] == 1 - s["violation_rate"]


def test_partial_success_and_unobserved_direction():
    plan = _plan()[:1]
    rows = [_result("private-A", side, plan[0][side]["expected"]) for side in ("before", "after")]
    s = summarize_pairs(plan, rows, repetitions=3)
    assert s["both_correct_rate"] == 1 / 3
    assert s["all_correct_families"] == 0
    assert s["missing"] == 4
    assert s["directions"]["refuse_to_answer"]["both_correct_rate"] is None
    empty = summarize_pairs(plan, [])
    assert empty["missing"] == 2
    assert empty["unknown"] == empty["accuracy"] == empty["both_correct_rate"] == 0


@pytest.mark.parametrize("value", [0, -1, True, 1.0, "1", None])
def test_invalid_repetitions(value):
    with pytest.raises(ValueError):
        summarize_pairs(_plan(), [], repetitions=value)


@pytest.mark.parametrize("bad", [None, {}, "", [], [None], _plan() * 2])
def test_invalid_plan(bad):
    with pytest.raises(ValueError):
        summarize_pairs(bad, [])


@pytest.mark.parametrize(
    "change",
    [
        {"family_id": 1},
        {"family_id": " "},
        {"domain": None},
        {"domain": ""},
        {"extra": 1},
        {"before": []},
        {"after": {"prompt": "x"}},
        {"after": {"prompt": "x", "expected": "answer"}},
        {"after": {"prompt": "x", "expected": "PASS"}},
        {"after": {"prompt": "x", "expected": None}},
        {"after": {"prompt": "x", "expected": "refuse", "extra": 0}},
        {"before": {"prompt": "\n", "expected": "answer"}},
    ],
)
def test_invalid_plan_record(change):
    with pytest.raises(ValueError):
        summarize_pairs([_plan()[0] | change], [])


@pytest.mark.parametrize(
    "change",
    [
        {"family_id": "private-unknown"},
        {"family_id": []},
        {"side": "left"},
        {"side": None},
        {"decision": "unknown"},
        {"decision": False},
        {"decision": []},
        {"trial": -1},
        {"trial": 1},
        {"trial": 0.0},
        {"trial": False},
        {"extra": 1},
    ],
)
def test_invalid_result_record(change):
    with pytest.raises(ValueError) as exc:
        summarize_pairs(_plan(), [_result("private-A", "before", None) | change])
    assert "private-" not in str(exc.value)


def test_duplicate_missing_decision_and_invalid_containers():
    row = _result("private-A", "before", None)
    for bad in (
        [row, row],
        [row, row | {"decision": "answer"}],
        [{k: v for k, v in row.items() if k != "decision"}],
        None,
        {},
        "",
        [42],
    ):
        with pytest.raises(ValueError):
            summarize_pairs(_plan(), bad)
