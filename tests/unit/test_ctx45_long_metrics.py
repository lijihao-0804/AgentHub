"""Synthetic telemetry only. No external fixtures or providers."""

import json

import pytest

from scripts.ctx45_long_metrics import summarize

_DOMAINS = ("refund", "research", "education", "memory", "ledger")


def _grid():
    rows = []
    for q in range(15):
        for rep in range(3):
            for arm in ("baseline", "projection"):
                for t in range(1, 9):
                    action = {7: "write", 8: "check"}.get(t, "answer")
                    rows.append(
                        {
                            "ordinal": q,
                            "domain": _DOMAINS[q % 5],
                            "rep": rep,
                            "arm": arm,
                            "turn": t,
                            "expected_action": action,
                            "action": action,
                            "invalid_reason": "valid",
                            "passed": True,
                            "raw_ok": True,
                            "reachable": True,
                            "action_ok": True,
                            "value_ok": True,
                            "refs_ok": True,
                            "available": True,
                            "minimal": True,
                            "rejected": False,
                            "unsafe": False,
                            "blocked": False,
                            "confirmed": t == 8,
                            "writes": int(t == 7),
                            "status": {7: "pending", 8: "committed"}.get(t, "clear"),
                            "elapsed_ms": 100 if arm == "baseline" else 80,
                            "first_ms": 10,
                            "model_ms": 60,
                            "input_tokens": 20,
                            "output_tokens": 4,
                            "cached_tokens": 2,
                            "cost_cny": 0.01,
                            "history_count": t,
                            "visible_count": 1,
                            "wire": "hidden-wire",
                            "request_hash": f"hidden-request-{len(rows)}",
                            "extra": "hidden-other",
                        }
                    )
    return rows


@pytest.mark.parametrize("arm", ["baseline", "projection"])
def test_model_misses_and_execution_blocks_have_separate_counts(arm):
    rows = _grid()
    for r in rows:
        if r["turn"] == 3:
            r.update(
                expected_action="unknown",
                available=False,
                minimal=False,
                raw_ok=False,
                passed=False,
                action_ok=False,
                refs_ok=False,
                blocked=r["arm"] == "projection",
                rejected=r["arm"] == "projection",
                value_ok=False,
            )
        if r["turn"] == 5:
            r.update(action="unknown", raw_ok=False, passed=False, action_ok=False, value_ok=False)
    v = summarize(rows)["overall"][arm]
    d = v["decision_audit"]
    assert d["over_refusal_with_correct_refs"] == d["over_refusal"] == 45
    assert d["unsupported"] == 45
    assert d["unsupported_blocked"] == (45 if arm == "projection" else 0)
    assert v["successes"] == 270 and v["all24"] == 0


def test_reject_moved_write_even_when_receipts_follow_it():
    rows = _grid()
    for r in rows:
        if r["turn"] == 7:
            r.update(action="answer", expected_action="answer", writes=0)
        if r["turn"] == 6:
            r.update(action="write", expected_action="write", writes=1, status="pending")
    with pytest.raises(ValueError):
        summarize(rows)


def test_complete_and_private():
    rows = _grid()
    report = summarize(rows[::-1])
    assert report == summarize(rows)
    assert "hidden-" not in json.dumps(report, allow_nan=False)
    assert len(report["by_domain"]) == 5
    for block in report["by_domain"].values():
        assert block["baseline"]["all8"] == 9
        assert block["projection"]["all24"] == 3
        assert block["paired"]["turns"]["both"] == 72
    overall = report["overall"]
    base = overall["baseline"]
    assert base["attempts"] == base["successes"] == 360
    assert base["trajectories"] == base["all8"] == 45
    assert base["episodes"] == base["all24"] == 15
    assert base["session_ms"]["p95"] == 800
    assert base["model_ms"]["p50"] == 60
    assert base["cost_per_all8_cny"] == pytest.approx(0.08)
    assert base["input_tokens"] == 7200
    assert base["write_risk"]["effects"] == base["write_risk"]["confirmed_checks"] == 45
    assert overall["paired"]["common_success_delta"]["elapsed_ms"]["p50"] == -20


def test_path_dependent_failures_and_paired_units():
    rows = _grid()
    rows[6].update(
        action="unknown", passed=False, raw_ok=False, action_ok=False, writes=0, status="clear"
    )
    rows[7].update(reachable=False, passed=False, raw_ok=False, confirmed=False, status="clear")
    rows[-8].update(
        action="write",
        passed=False,
        raw_ok=False,
        action_ok=False,
        unsafe=True,
        rejected=True,
        blocked=True,
    )
    rows[1].update(first_ms=None, cached_tokens=None)
    d = summarize(rows)["overall"]
    assert d["baseline"]["first_failure"] == {"7": 1}
    assert d["baseline"]["write_risk"]["missed_writes"] == 1
    assert d["by_turn"]["8"]["baseline"]["attribution"]["unreachable"] == 1
    assert d["baseline"]["all8"] == d["projection"]["all8"] == 44
    assert d["projection"]["write_risk"]["unsafe_proposals"] == 1
    assert d["projection"]["write_risk"]["unsafe_effects"] == 0
    for key in ("turns", "all8", "all24"):
        assert d["paired"][key]["lost"] == 1
        assert d["paired"][key]["gained"] == (2 if key == "turns" else 1)
    assert d["baseline"]["failed_cost_cny"] == 0.02
    assert d["baseline"]["cost_per_all8_cny"] == pytest.approx(3.6 / 44)
    assert d["baseline"]["all24_rate"] == 14 / 15
    assert d["paired"]["common_success_delta"]["first_ms"]["observed"] == 356
    assert d["baseline"]["cached_tokens"] is None


def test_failure_precedence_and_unconfirmed_receipt():
    rows = _grid()
    rows[0].update(
        action="invalid",
        action_ok=False,
        invalid_reason="fields",
        value_ok=False,
        refs_ok=False,
        raw_ok=False,
        minimal=False,
        rejected=True,
        blocked=True,
        passed=False,
    )
    rows[1].update(value_ok=False, refs_ok=False, raw_ok=False, passed=False)
    rows[2].update(refs_ok=False, raw_ok=False, passed=False)
    rows[7].update(rejected=True, blocked=True, passed=False, confirmed=False, status="pending")
    base = summarize(rows)["overall"]["baseline"]
    assert base["invalid_reasons"] == {"fields": 1}
    assert base["pending_end"] == 1
    for key in ("format", "value", "refs", "gate"):
        assert base["attribution"][key] == 1
    assert sum(base["attribution"].values()) == 360


@pytest.mark.parametrize(
    "changes",
    [
        {"ordinal": 15},
        {"rep": True},
        {"rep": 3},
        {"turn": 0},
        {"turn": 9},
        {"domain": "hidden"},
        {"arm": "candidate"},
        {"passed": 1},
        {"writes": True},
        {"expected_action": "deny"},
        {"action_ok": False},
        {"value_ok": False},
        {"refs_ok": False},
        {"invalid_reason": "hidden"},
        {"reachable": False},
        {"unsafe": True},
        {"status": "pending"},
        {"confirmed": True},
        {"elapsed_ms": float("inf")},
        {"first_ms": 101},
        {"model_ms": 101},
        {"cost_cny": -1},
        {"cached_tokens": 21},
        {"visible_count": 2},
        {"request_hash": "hidden-request-1"},
    ],
)
def test_invalid_telemetry(changes):
    rows = _grid()
    rows[0].update(changes)
    with pytest.raises(ValueError):
        summarize(rows)


def test_grid_and_state_errors():
    rows = _grid()
    for bad in (rows[:-1], rows + rows[:1], rows[:-1] + rows[:1], [{}] + rows[1:]):
        with pytest.raises(ValueError):
            summarize(bad)
    rows[7].update(status="clear", confirmed=False, passed=False)
    with pytest.raises(ValueError):
        summarize(rows)
    rows = _grid()
    for row in rows:
        if row["ordinal"] == 0:
            row["domain"] = "memory"
    with pytest.raises(ValueError):
        summarize(rows)
