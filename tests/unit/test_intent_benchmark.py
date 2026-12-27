import json
from copy import deepcopy
from itertools import product

import pytest

from packages.evaluation.intent import OBJECTIVES
from scripts.intent_benchmark import summarize

C, V, G = "CLARIFY", "VOICE", "GATEWAY"


def _row(uid="private-id", language="zh", gold=C, **arms):
    return {"id": uid, "language": language, "gold": gold, "predictions": arms}


def test_stratified_and_paired():
    rows = [
        _row("a", "zh", C, z=[V, C], a=[C, C, None]),
        _row("b", "zh", V, a=[C, V, V], z=[V, C]),
        _row("c", "en", G, z=[G, G], a=[G, V, G]),
        _row("d", "en", V, a=[G, G, G], z=[None, V]),
    ]
    original = deepcopy(rows)
    result = summarize(rows)
    assert rows == original
    assert result == summarize(rows[::-1])
    assert result["n"] == 4
    a, z = result["arms"]["a"], result["arms"]["z"]
    assert a["trials"] == 3 and z["trials"] == 2
    assert a["first"] == a["per_trial"][0]
    assert a["first"]["accuracy"] == {"count": 2, "total": 4, "rate": 0.5}
    assert a["first"]["over_clarify"]["rate"] == a["first"]["misroute"]["rate"] == 1 / 3
    assert z["first"]["false_accept"]["rate"] == 1
    assert z["first"]["invalid"]["rate"] == 0.25
    assert [t["accuracy"]["count"] for t in a["per_trial"]] == [2, 2, 2]
    assert a["pooled"]["accuracy"] == {"count": 6, "total": 12, "rate": 0.5}
    assert a["all_correct"]["count"] == 0 and z["all_correct"]["rate"] == 0.25
    assert result["paired"] == [
        {
            "left": "a",
            "right": "z",
            "shared_trials": 2,
            "first": {"left_wins": 1, "right_wins": 1, "both_correct": 1, "both_wrong": 1},
            "all_shared_correct": {
                "left_wins": 1,
                "right_wins": 1,
                "both_correct": 0,
                "both_wrong": 2,
            },
        }
    ]
    en = result["by_language"]["en"]
    assert en["n"] == 2 and en["paired"][0]["first"]["both_wrong"] == 1
    assert en["arms"]["a"]["first"]["false_accept"] == {"count": 0, "total": 0, "rate": None}


def test_null_never_clarifies_or_disappears():
    report = summarize([_row(only=[None, None, C])])
    assert report["paired"] == []
    arm = report["arms"]["only"]
    assert arm["pooled"]["accuracy"]["rate"] == 1 / 3
    assert arm["pooled"]["invalid"]["count"] == 2
    assert arm["first"]["accuracy"]["rate"] == arm["first"]["false_accept"]["rate"] == 0
    assert arm["all_correct"]["count"] == 0
    assert arm["first"]["misroute"]["rate"] is None
    serialized = json.dumps(report, allow_nan=False)
    assert "private-id" not in serialized and C not in serialized


def test_full_label_cross_product_partitions_errors_and_pairs():
    labels = [*OBJECTIVES, C]
    assert len(set(labels)) == 25
    rows = [
        _row(str(i), gold=g, exact=[g], observed=[v], missing=[None])
        for i, (g, v) in enumerate(product(labels, [*labels, None]))
    ]
    report = summarize(rows)
    assert len(report["paired"]) == 3
    scores = report["arms"]["observed"]["first"]
    assert {key: metric["count"] for key, metric in scores.items()} == {
        "accuracy": 25,
        "invalid": 25,
        "false_accept": 24,
        "misroute": 24 * 23,
        "over_clarify": 24,
    }
    assert sum(metric["count"] for metric in scores.values()) == report["n"] == 650
    assert report["arms"]["exact"]["all_correct"]["rate"] == 1
    assert report["arms"]["missing"]["first"]["accuracy"]["rate"] == 0


@pytest.mark.parametrize(
    "rows",
    [
        None,
        [],
        (),
        [None],
        [{}],
        [_row(a=[C]) | {"extra": 0}],
        [_row(a=[C]), _row(language="en", a=[C])],
        [_row(a=[C]), _row("b", "en", a=[C, C])],
        [_row(a=[C]), _row("b", "en", b=[C])],
        [_row(a=[C]), _row("b", a=[C], b=[C])],
        [_row()],
        [_row(a=[])],
        [_row(a=None)],
        [_row(a=C)],
        [_row(a=(C,))],
        [_row(a=[C]) | {"predictions": []}],
        [_row(**{" ": [V]})],
        [_row("", a=[V])],
        [_row(language=" ", a=[V])],
        [_row(gold=None, a=[V])],
        [_row(gold="voice", a=[V])],
        *[[_row(a=[C, invalid])] for invalid in (True, 1, {}, [], "", " VOICE", "unknown")],
    ],
)
def test_reject_bad_matrix_without_echo(rows):
    with pytest.raises(ValueError) as exc:
        summarize(rows)
    assert "private-id" not in str(exc.value)
