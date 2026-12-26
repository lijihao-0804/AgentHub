"""Purely synthetic pass/fail matrices, with no dataset access."""

import json
import random
from copy import deepcopy

import pytest

from scripts import ctx43_stats


def _rows(family="one", domain="d", window=1024, baseline="000000", candidate="111111"):
    return [
        dict(
            family=family,
            domain=domain,
            side=side,
            window=window,
            arm=arm,
            rep=rep,
            passed=bits[3 * i + rep] == "1",
        )
        for arm, bits in (("baseline", baseline), ("candidate", candidate))
        for i, side in enumerate(("a", "b"))
        for rep in range(3)
    ]


def test_denominators_and_same_repetition_pairing():
    rows = _rows(baseline="111100", candidate="110001")
    report = ctx43_stats.paired(rows)
    assert report["schema"] == "ctx43.paired.v1"
    assert json.loads(json.dumps(report, allow_nan=False)) == report
    w = report["windows"]["1024"]
    b = w["overall"]
    assert b == w["by_domain"]["d"]
    assert b["families"] == 1 and b["small_sample"]
    assert b["denominators"] == {
        "accuracy": 6,
        "all3": 2,
        "any3": 2,
        "family_both": 3,
        "family_all3": 1,
    }
    assert b["baseline"] == {
        "accuracy": 4 / 6,
        "all3": 0.5,
        "any3": 1,
        "family_both": 1 / 3,
        "family_all3": 0,
    }
    assert b["candidate"] == {
        "accuracy": 0.5,
        "all3": 0,
        "any3": 1,
        "family_both": 0,
        "family_all3": 0,
    }
    assert b["delta"]["accuracy"] == {
        "estimate": -1 / 6,
        "ci95": [-1 / 6, -1 / 6],
        "degenerate": True,
    }


def test_fixed_domain_weights_prevent_spurious_variation():
    rows = _rows("one") + _rows("two") + _rows("three", "e", 1024, "111111", "000000")
    report = ctx43_stats.paired(rows)
    w = report["windows"]["1024"]
    assert w["by_domain"]["d"]["families"] == 2
    assert w["by_domain"]["e"]["delta"]["accuracy"]["estimate"] == -1
    assert w["overall"]["candidate"]["family_all3"] == 2 / 3
    for delta in w["overall"]["delta"].values():
        assert delta == {"estimate": 1 / 3, "ci95": [1 / 3, 1 / 3], "degenerate": True}


def test_family_is_resampling_unit_and_arms_stay_paired():
    rows = _rows("one") + _rows("two", baseline="111111", candidate="000000")
    rows += _rows("one", window=512, candidate="000000")
    rows += _rows("two", window=512, baseline="111111")
    windows = ctx43_stats.paired(rows)["windows"]
    # Opposite effects on two whole families. Splitting repeats would narrow this.
    for effect in windows["1024"]["overall"]["delta"].values():
        assert effect == {"estimate": 0, "ci95": [-1, 1], "degenerate": False}
    # Between-family variation but no within-pair differences.
    for effect in windows["512"]["overall"]["delta"].values():
        assert effect == {"estimate": 0, "ci95": [0, 0], "degenerate": True}


def test_stable_under_reordering_without_mutating_rows_or_global_rng():
    rows = []
    for i in range(20):
        rows.extend(_rows(str(i), str(i % 2), candidate="1" * (i % 7) + "0" * (6 - i % 7)))
    before = deepcopy(rows)
    state = random.getstate()
    report = ctx43_stats.paired(rows)
    assert not report["windows"]["1024"]["overall"]["small_sample"]
    assert rows == before
    random.Random(7).shuffle(rows)
    assert ctx43_stats.paired(rows) == report
    assert random.getstate() == state


@pytest.mark.parametrize("bad", [None, {}, [], (), [None], [{}]])
def test_reject_invalid_containers(bad):
    with pytest.raises(ValueError):
        ctx43_stats.paired(bad)


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("family", ""),
        ("family", []),
        ("domain", " "),
        ("domain", None),
        ("side", "c"),
        ("side", []),
        ("window", True),
        ("window", 1024.0),
        ("window", 0),
        ("window", -1),
        ("arm", "other"),
        ("arm", {}),
        ("rep", False),
        ("rep", 0.0),
        ("rep", 3),
        ("rep", -1),
        ("passed", 1),
        ("passed", None),
        ("extra", "private"),
    ],
)
def test_reject_invalid_cell_types_or_extra_fields(key, bad):
    rows = _rows()
    rows[0][key] = bad
    with pytest.raises(ValueError):
        ctx43_stats.paired(rows)


@pytest.mark.parametrize("key", ["arm", "side", "rep"])
def test_reject_missing_whole_dimension(key):
    rows = _rows()
    with pytest.raises(ValueError, match="incomplete"):
        ctx43_stats.paired([row for row in rows if row[key] != rows[0][key]])


def test_reject_gaps_domain_changes_and_duplicate_substitution():
    rows = _rows()
    with pytest.raises(ValueError, match="incomplete"):
        ctx43_stats.paired(rows[:-1])
    with pytest.raises(ValueError, match="duplicate"):
        ctx43_stats.paired(rows[:-1] + [dict(rows[0], passed=True)])
    with pytest.raises(ValueError, match="incomplete"):
        ctx43_stats.paired(rows + _rows("two") + _rows(window=512))
    with pytest.raises(ValueError, match="domain"):
        ctx43_stats.paired(rows + _rows(domain="other", window=512))
    del rows[0]["passed"]
    with pytest.raises(ValueError, match="fields"):
        ctx43_stats.paired(rows)
