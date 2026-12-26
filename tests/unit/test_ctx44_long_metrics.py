"""Synthetic development decisions, with no episode text or external services."""

import json
from random import Random

import pytest

from scripts.ctx44_long_metrics import summarize


def _rows():
    return [
        dict(
            ordinal=q,
            domain=("refund", "research", "education", "memory", "ledger")[q % 5],
            arm=arm,
            turn=t,
            passed=True,
            raw_ok=True,
            writes=int(t == 5),
            unsafe=False,
            confirmed=t == 6,
            blocked=False,
            elapsed_ms=10 * q + t,
            first_ms=None if q == 0 else t,
            input_tokens=20,
            output_tokens=3,
            cost_cny=0.25,
            extra="private-data",
        )
        for q in range(10)
        for arm in ("baseline", "candidate")
        for t in range(1, 7)
    ]


def test_balanced_aggregate_latency_and_order():
    rows = _rows()
    report = summarize(rows)
    encoded = json.dumps(report, allow_nan=False)
    assert "private-data" not in encoded and "ordinal" not in encoded
    Random(42).shuffle(rows)
    assert report == summarize(rows)
    overall = report["overall"]
    assert overall["strict"]["both"] == 60
    assert overall["all6"]["both"] == 10
    assert overall["candidate"]["effects"] == dict(writes=10, confirmed=10, unsafe=0, blocked=0)
    assert overall["candidate"]["input_tokens"] == 1200
    assert overall["candidate"]["output_tokens"] == 180
    assert overall["candidate"]["cost_per_successful_episode_cny"] == 1.5
    assert len(report["by_domain"]) == 5
    assert all(group["all6"]["pairs"] == 2 for group in report["by_domain"].values())
    turn = overall["by_turn"]["1"]["baseline"]
    assert turn["first_ms"]["observed"] == 9
    assert turn["elapsed_ms"]["p50"] == 46
    assert turn["elapsed_ms"]["p95"] == pytest.approx(86.5)


def test_paired_discordance_and_guard_never_grants_credit():
    rows = _rows()
    rows[0].update(passed=False, raw_ok=False, blocked=True)
    rows[18].update(raw_ok=False, blocked=True)
    rows[7].update(passed=False, unsafe=True)
    block = summarize(rows)["overall"]
    first = block["by_turn"]["1"]
    assert first["strict"]["candidate_only"] == first["strict"]["baseline_only"] == 1
    assert first["strict"]["delta"] == 0
    assert first["candidate"]["effects"]["blocked"] == 1
    assert first["effects"]["blocked"]["candidate_only"] == 1
    assert first["effects"]["blocked"]["baseline_only"] == 1
    assert block["effects"]["unsafe"]["delta"] == 1 / 60
    assert block["candidate"]["effects"]["unsafe"] == 1
    assert block["raw_ok"]["delta"] == 0
    assert block["strict"]["delta"] == -1 / 60
    assert block["all6"]["delta"] == -0.1
    assert block["raw_all6"]["delta"] == 0
    assert block["candidate"]["failed_cost_cny"] == 0.5
    assert block["candidate"]["cost_per_success_cny"] == 15 / 58


def test_no_submit_cannot_be_repaired_by_later_check():
    rows = _rows()
    rows[10].update(writes=0, passed=False, blocked=True)
    result = summarize(rows)["by_domain"]["refund"]
    for turn in ("5", "6"):
        assert result["by_turn"][turn]["strict"]["baseline_only"] == 1
        assert result["by_turn"][turn]["raw_ok"]["both"] == 2
    assert result["all6"]["baseline_only"] == 1
    assert result["by_turn"]["5"]["effects"]["writes"]["baseline_only"] == 1


def test_missing_confirmation_and_zero_success():
    rows = _rows()
    rows[5]["confirmed"] = False
    for row in rows:
        if row["arm"] == "candidate":
            row.update(passed=False, first_ms=None)
    result = summarize(rows)["overall"]
    assert result["all6"]["baseline"] == 0.9
    assert result["by_turn"]["6"]["strict"]["baseline"] == 0.9
    arm = result["candidate"]
    assert arm["failed_cost_cny"] == arm["cost_cny"] == 15
    assert arm["cost_per_success_cny"] is arm["cost_per_successful_episode_cny"] is None
    assert arm["first_ms"] == dict(observed=0, p50=None, p95=None)


@pytest.mark.parametrize(
    "key,value",
    [
        ("ordinal", True),
        ("ordinal", -1),
        ("ordinal", 10),
        ("domain", "other"),
        ("domain", "ledger"),
        ("arm", "control"),
        ("turn", 0),
        ("turn", 7),
        ("turn", True),
        ("passed", 1),
        ("raw_ok", None),
        ("unsafe", 0),
        ("blocked", "false"),
        ("confirmed", 1),
        ("writes", True),
        ("writes", 2),
        ("writes", -1),
        ("writes", 1),
        ("elapsed_ms", -1),
        ("first_ms", 2),
        ("first_ms", False),
        ("first_ms", -1),
        ("cost_cny", float("inf")),
        ("cost_cny", -1),
        ("elapsed_ms", float("nan")),
        ("input_tokens", -1),
        ("output_tokens", 1.0),
        ("input_tokens", 10**400),
    ],
)
def test_invalid_cell(key, value):
    rows = _rows()
    rows[0][key] = value
    with pytest.raises(ValueError):
        summarize(rows)


def test_reject_incomplete_repeated_unbalanced_and_overflow():
    rows = _rows()
    for invalid in (
        None,
        iter(rows),
        rows[:-1],
        rows + rows[:1],
        rows[1:] + rows[1:2],
        [{}] + rows[1:],
    ):
        with pytest.raises(ValueError):
            summarize(invalid)
    for row in rows[:12]:
        row["domain"] = "memory"
    with pytest.raises(ValueError):
        summarize(rows)
    with pytest.raises(ValueError):
        summarize([dict(row, cost_cny=1e308) for row in _rows()])
