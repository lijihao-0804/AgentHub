"""Synthetic measurements only."""

import json

import pytest

from scripts import ctx45_long_metrics as legacy
from scripts.ctx46_long_metrics import summarize
from tests.unit.test_ctx45_long_metrics import _grid as old_grid


def _grid():
    rows = old_grid()
    rows.extend(
        dict(r, ordinal=r["ordinal"] + 15, request_hash="extra-" + r["request_hash"])
        for r in rows.copy()
        if r["ordinal"] < 5
    )
    for row in rows:
        if row["arm"] == "projection":
            row["arm"] = "candidate"
    return rows


def test_complete_private_and_order_independent():
    rows = _grid()
    before = json.dumps(rows)
    report = summarize(rows)
    assert before == json.dumps(rows)
    assert report == summarize(rows[::-1])
    assert report["schema"] == "ctx46.long.v1"
    assert "hidden-" not in json.dumps(report, allow_nan=False)
    assert len(report["by_domain"]) == 5
    for block in [report["overall"], *report["by_domain"].values()]:
        n = 20 if block is report["overall"] else 4
        assert block["paired"]["all24"]["both"] == n
        assert block["paired"]["all8"]["pairs"] == 3 * n
        assert block["paired"]["turns"]["pairs"] == 24 * n
        for arm in ("baseline", "candidate"):
            data = block[arm]
            assert data["all24"] == n
            assert data["all8"] == data["write_risk"]["confirmed_checks"] == 3 * n
            assert data["successes"] == 24 * n
            audit = data["first_error_audit"]
            assert audit["episodes"] == n
            assert audit["zero_pass_episodes"] == audit["zero_pass"]["trajectories"] == 0
            assert audit["all"]["failed"] == 0
            for turn in map(str, range(1, 9)):
                assert block["by_turn"][turn][arm]["attempts"] == 3 * n
                assert audit["all"]["by_turn"][turn]["at_risk"] == 3 * n
                assert audit["zero_pass"]["by_turn"][turn]["at_risk"] == 0


def test_domain_first_error_denominators_and_cascades():
    rows = _grid()
    for r in rows:
        if r["arm"] != "candidate":
            continue
        q, rep, turn = r["ordinal"], r["rep"], r["turn"]
        if (q == 0 or (q == 5 and rep == 1)) and turn >= 7:
            r.update(raw_ok=False, passed=False, status="clear", confirmed=False, writes=0)
            if turn == 7:
                r.update(action="unknown", action_ok=False)
            else:
                r.update(reachable=False)
        if q == 0 and rep < 2 and turn == 2:
            r.update(raw_ok=False, passed=False, value_ok=rep == 1, refs_ok=False)
    report = summarize(rows)
    block = report["by_domain"][rows[0]["domain"]]
    data = block["candidate"]
    assert data["first_failure"] == {"2": 2, "7": 2}
    assert data["decision_audit"]["unreachable"] == 4
    assert data["all24"] == 2 and block["paired"]["all8"]["lost"] == 4
    audit = data["first_error_audit"]
    assert audit["zero_pass_episodes"] == 1
    assert audit["all"]["failed"] == 4
    assert audit["zero_pass"]["failed"] == audit["zero_pass"]["trajectories"] == 3
    assert audit["all"]["by_turn"]["7"]["at_risk"] == 10
    assert audit["all"]["by_turn"]["8"]["at_risk"] == 8
    turns = audit["zero_pass"]["by_turn"]
    assert turns["2"]["by_stage"]["value"] == turns["2"]["by_stage"]["refs"] == 1
    assert turns["7"]["at_risk"] == turns["7"]["by_stage"]["action"] == 1
    assert turns["8"]["at_risk"] == turns["8"]["failed"] == 0
    assert report["overall"]["candidate"]["first_error_audit"]["zero_pass"] == audit["zero_pass"]
    assert block["baseline"]["first_error_audit"]["all"]["failed"] == 0


def test_complete_domain_loss_keeps_every_trajectory():
    rows = _grid()
    for r in rows:
        if r["domain"] == rows[0]["domain"] and r["turn"] == 1:
            r.update(rejected=True, blocked=True, passed=False)
    data = summarize(rows)["by_domain"][rows[0]["domain"]]["baseline"]
    audit = data["first_error_audit"]
    assert audit["zero_pass_episodes"] == audit["episodes"] == 4
    assert audit["zero_pass"] == audit["all"]
    assert audit["all"]["by_turn"]["1"]["by_stage"]["gate"] == 12
    assert data["cost_per_all8_cny"] is None


def test_grid_and_arm_contracts_are_version_specific():
    rows = _grid()
    old = old_grid()
    with pytest.raises(ValueError):
        legacy.summarize(
            [dict(r, arm="projection" if r["arm"] == "candidate" else "baseline") for r in rows]
        )
    for bad in (old, rows[:720], rows[:-1] + rows[:1], [{}] + rows[1:]):
        with pytest.raises(ValueError):
            summarize(bad)
    for r in rows:
        if r["ordinal"] == 19:
            r["domain"] = rows[0]["domain"]
    with pytest.raises(ValueError):
        summarize(rows)


@pytest.mark.parametrize(
    "change",
    [
        {"arm": "projection"},
        {"ordinal": 20},
        {"minimal": False},
        {"rep": False},
        {"request_hash": "hidden-request-0"},
        {"status": "pending"},
        {"elapsed_ms": float("nan")},
    ],
)
def test_candidate_telemetry_is_checked(change):
    rows = _grid()
    rows[-1].update(change)
    with pytest.raises(ValueError):
        summarize(rows)
