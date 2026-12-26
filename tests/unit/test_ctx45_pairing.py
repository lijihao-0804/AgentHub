"""Synthetic balanced grids for the CTX45 size gate."""

import json

import pytest

from scripts.ctx44_pairing import summarize


def _grid(n=20):
    return [
        dict(
            ordinal=q,
            family=f"synthetic-{q % (5 * n)}",
            domain=f"d{q % 5}",
            arm=arm,
            rep=rep,
            passed=arm == "baseline" or q != 10 * n - 1 or rep != 2,
            elapsed_ms=50,
            first_ms=10,
            cost_cny=0.01,
            input_tokens=7,
            output_tokens=2,
            cached_tokens=None,
            extra="omit-this",
        )
        for q in range(10 * n)
        for rep in range(3)
        for arm in ("baseline", "candidate")
    ]


def test_full_grid_includes_last_repetition_and_preserves_privacy():
    rows = _grid()
    report = summarize(rows[::-1], families_per_domain=20)
    data = json.dumps(report, allow_nan=False)
    assert all(key not in data for key in ("synthetic-", "omit-this", "ordinal"))
    overall = report["overall"]
    assert overall["families"] == 100
    assert overall["denominators"] == dict(
        accuracy=600, all3=200, any3=200, family_both=300, family_all3=100
    )
    assert overall["common_success"]["pairs"] == 599
    assert overall["candidate"]["cost_cny"] == pytest.approx(6)
    assert overall["candidate"]["failed_cost_cny"] == 0.01
    assert overall["delta"]["accuracy"]["estimate"] == -1 / 600
    assert overall["delta"]["family_all3"]["estimate"] == -1 / 100
    assert len(report["by_domain"]) == 5
    for block in report["by_domain"].values():
        assert block["families"] == 20
        assert block["baseline"]["attempts"] == 120
    assert report["by_domain"]["d4"]["common_success"]["pairs"] == 119


def test_size_is_explicit_and_keyword_only():
    old = _grid(10)
    assert summarize(old) == summarize(old, families_per_domain=10)
    with pytest.raises(TypeError):
        summarize(_grid(), 20)
    with pytest.raises(ValueError):
        summarize(_grid())
    with pytest.raises(ValueError):
        summarize(old, families_per_domain=20)


@pytest.mark.parametrize("n", [True, False, None, 10.0, 20.0, "20", 0, 19, 21])
def test_reject_invalid_design(n):
    with pytest.raises(ValueError, match="10 or 20"):
        summarize(_grid(), families_per_domain=n)


def test_reject_incomplete_duplicate_and_unbalanced_grids():
    rows = _grid()
    for invalid in (rows[:-1], rows + rows[:1], rows[:-1] + rows[:1]):
        with pytest.raises(ValueError):
            summarize(invalid, families_per_domain=20)
    for row in rows:
        if row["ordinal"] == 199:
            row["domain"] = "d0"
    with pytest.raises(ValueError):
        summarize(rows, families_per_domain=20)
    for row in rows:
        if row["ordinal"] == 99:
            row["domain"] = "d0"
    with pytest.raises(ValueError):
        summarize(rows, families_per_domain=20)
