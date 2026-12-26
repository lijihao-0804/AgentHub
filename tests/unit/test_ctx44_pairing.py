"""Synthetic CTX44 experiments only."""

import json
from random import Random

import pytest

from scripts.ctx44_pairing import summarize


def _rows():
    # Two questions per family, deliberately nonadjacent.
    return [
        dict(
            ordinal=q,
            family=f"private-{q % 50}",
            domain=f"d{q % 5}",
            arm=arm,
            rep=r,
            passed=r == 0,
            elapsed_ms=100,
            first_ms=20,
            cost_cny=0.5,
            input_tokens=10,
            output_tokens=5,
            cached_tokens=2,
            extra="never-emit",
        )
        for q in range(100)
        for r in (0, 1, 2)
        for arm in ("baseline", "candidate")
    ]


def test_stratified_deltas_and_privacy():
    rows = _rows()
    for row in rows:
        if row["arm"] == "candidate":
            row["passed"] = row["domain"] == "d0"
    report = summarize(rows)
    data = json.dumps(report, allow_nan=False)
    for key in ("ordinal", "private-", "never-emit", '"family"'):
        assert key not in data
    group = report["overall"]
    assert group["families"] == 50
    assert group["baseline"]["any3"] == 1
    assert group["baseline"]["all3"] == 0
    for metric, expected in (("accuracy", -2 / 15), ("all3", 0.2), ("any3", -0.8)):
        delta = group["delta"][metric]
        assert delta["estimate"] == pytest.approx(expected)
        assert delta["ci95"] == pytest.approx([expected, expected])
        assert delta["degenerate"]
    assert report["by_domain"]["d0"]["candidate"]["accuracy"] == 1
    assert report["by_domain"]["d1"]["candidate"]["accuracy"] == 0
    assert report["by_domain"]["d1"]["common_success"]["pairs"] == 0
    assert group["candidate"]["attempts"] == 300
    assert group["candidate"]["successes"] == 60
    assert group["candidate"]["failed_cost_cny"] == 120
    assert group["candidate"]["cost_per_success_cny"] == 2.5
    assert group["candidate"]["input_tokens"] == 3000
    assert group["candidate"]["output_tokens"] == 1500
    assert group["candidate"]["cached_tokens"] == 600


def test_family_resampling_is_deterministic_and_paired():
    rows = _rows()
    for row in rows:
        row["passed"] = row["ordinal"] % 50 < 25
    rows[1]["passed"] = False
    report = summarize(rows)
    Random(13).shuffle(rows)
    assert summarize(rows) == report
    delta = report["overall"]["delta"]
    assert delta["accuracy"]["estimate"] == -1 / 300
    assert delta["all3"]["estimate"] == -1 / 100
    assert not delta["accuracy"]["degenerate"]
    assert delta["any3"]["ci95"] == [0, 0]
    assert report["by_domain"]["d1"]["delta"]["accuracy"]["ci95"] == [0, 0]


def test_paired_latency_excludes_unmatched_and_missing():
    rows = _rows()
    for row in rows:
        row["passed"] = False
    for i, elapsed in enumerate((100, 80, 200, 220, 900)):
        rows[i].update(passed=True, elapsed_ms=elapsed)
    rows[7]["passed"] = True
    rows[1].update(first_ms=None, cached_tokens=None)
    rows[3]["first_ms"] = 10
    result = summarize(rows)["overall"]
    assert result["candidate"]["cached_tokens"] is None
    assert result["candidate"]["cache_observed"] == 299
    assert result["candidate"]["first_ms"]["observed"] == 299
    common = result["common_success"]
    assert common["pairs"] == 2
    assert common["baseline"]["elapsed_ms"]["p50"] == 150
    assert common["baseline"]["elapsed_ms"]["p95"] == 195
    assert common["baseline"]["first_ms"]["observed"] == 1
    assert common["delta"]["first_ms"]["p50"] == -10
    assert common["delta"]["elapsed_ms"]["p95"] == 18


def test_nonfinite_interpolation_rejected():
    rows = _rows()
    for row in rows:
        row["passed"] = False
    for i, elapsed in enumerate((1e308, 100, 100, 1e308)):
        rows[i].update(passed=True, elapsed_ms=elapsed)
    with pytest.raises(ValueError):
        summarize(rows)


def test_no_success_no_observations():
    rows = _rows()
    for row in rows:
        row.update(passed=False, first_ms=None)
    result = summarize(rows)["overall"]
    assert result["candidate"]["cost_per_success_cny"] is None
    assert result["candidate"]["failed_cost_cny"] == result["candidate"]["cost_cny"] == 150
    assert result["baseline"]["first_ms"]["p95"] is None
    assert result["common_success"]["delta"]["elapsed_ms"]["p50"] is None
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(
    "field,value",
    [
        ("ordinal", True),
        ("ordinal", 100),
        ("ordinal", -1),
        ("rep", -1),
        ("rep", True),
        ("rep", 3),
        ("arm", "extra"),
        ("passed", 1),
        ("family", ""),
        ("domain", " d"),
        ("family", "changed"),
        ("domain", "d1"),
        ("first_ms", 101),
        ("elapsed_ms", None),
        ("elapsed_ms", float("inf")),
        ("first_ms", -1),
        ("cost_cny", False),
        ("cost_cny", float("nan")),
        ("cost_cny", -1),
        ("input_tokens", None),
        ("output_tokens", 1.0),
        ("cached_tokens", 11),
        ("cached_tokens", False),
    ],
)
def test_invalid_cells(field, value):
    rows = _rows()
    rows[0][field] = value
    with pytest.raises(ValueError):
        summarize(rows)


def test_grid_and_membership():
    rows = _rows()
    for invalid in (rows[:-1], rows + rows[:1], rows[1:] + rows[1:2], [{}] + rows[1:]):
        with pytest.raises(ValueError):
            summarize(invalid)
    for row in rows:
        if row["ordinal"] == 0:
            row["domain"] = "d1"
    with pytest.raises(ValueError):
        summarize(rows)
    for row in rows:
        if row["ordinal"] == 50:
            row["domain"] = "d1"
    with pytest.raises(ValueError):
        summarize(rows)
    for row in rows:
        if row["ordinal"] == 50:
            row["family"] = "private-1"
    with pytest.raises(ValueError):
        summarize(rows)
