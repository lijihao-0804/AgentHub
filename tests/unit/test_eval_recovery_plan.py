"""Crash windows around irreversible evaluation dispatch."""

import sqlite3
from contextlib import closing

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.statistics.recovery_plan import plan_recovery

BOUND = {"plan_id": "experiment-a", "database_id": "db-a", "version": 1}


def trial(slot):
    return {
        **BOUND,
        "slot": slot,
        "execution_key": f"case-{slot}",
        "request_hash": canonical_json_hash({"slot": slot, "model_version": "v2"}),
    }


@pytest.mark.parametrize(
    ("interrupt", "expected"),
    [
        ("claim_rollback", "UNSENT"),
        ("claimed", "RESERVED"),
        ("sent_no_ack", "RESERVED"),
        ("usage_rollback", "DISPATCHED"),
        ("usage_failed", "METERING_FAILED"),
        ("save_rollback", "RESULT_MISSING"),
        ("saved_no_ack", "COMPLETE"),
    ],
)
def test_crash_and_resume(interrupt, expected):
    plan = [trial(0), trial(1)]
    deliveries = []

    def stop(point):
        if interrupt == point:
            raise TimeoutError(point)

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE ledger(slot INTEGER PRIMARY KEY, state TEXT, result_hash TEXT)")
        db.execute("CREATE TABLE results(slot INTEGER PRIMARY KEY, verdict TEXT)")
        with db:
            db.executemany("INSERT INTO ledger VALUES (?, 'UNSENT', NULL)", [(0,), (1,)])

        def recover():
            rows = []
            for raw in db.execute("SELECT * FROM ledger LEFT JOIN results USING(slot)"):
                row = dict(raw)
                verdict = row.pop("verdict")
                if verdict:
                    row["saved_hash"] = canonical_json_hash(verdict)
                rows.append({**trial(row["slot"]), **row})
            return plan_recovery(plan[::-1], rows, **BOUND)

        def send(slot, fault=lambda _: None):
            with db:
                assert (
                    db.execute(
                        "UPDATE ledger SET state='RESERVED' WHERE slot=? AND state='UNSENT'",
                        (slot,),
                    ).rowcount
                    == 1
                )
                fault("claim_rollback")
            fault("claimed")
            deliveries.append(slot)
            fault("sent_no_ack")
            with db:
                db.execute("UPDATE ledger SET state='DISPATCHED' WHERE slot=?", (slot,))
            if slot == 0 and interrupt == "usage_failed":
                with db:
                    db.execute("UPDATE ledger SET state='METERING_FAILED' WHERE slot=?", (slot,))
                fault("usage_failed")
            with db:
                db.execute(
                    "UPDATE ledger SET state='METERED', result_hash=? WHERE slot=?",
                    (canonical_json_hash("FAIL"), slot),
                )
                fault("usage_rollback")
            with db:
                db.execute("INSERT INTO results VALUES (?, 'FAIL')", (slot,))
                fault("save_rollback")
            fault("saved_no_ack")

        with pytest.raises(TimeoutError, match=interrupt):
            send(0, stop)
        snapshot = recover()
        assert snapshot["by_slot"] == [expected, "UNSENT"]
        assert snapshot["dispatchable"] == ([0, 1] if expected == "UNSENT" else [1])
        for slot in snapshot["dispatchable"]:
            send(slot)
        assert deliveries == ([1] if interrupt == "claimed" else [0, 1])
        assert recover() == {
            "by_slot": ["COMPLETE" if expected == "UNSENT" else expected, "COMPLETE"],
            "dispatchable": [],
        }
        with db:
            db.execute("UPDATE results SET verdict='PASS' WHERE slot=1")
        assert recover()["by_slot"][1] == "CONFLICT"


def test_gaps_do_not_imply_permission_and_conflict_stops_batch():
    plan = [trial(i) for i in range(3)]
    rows = [dict(plan[2], state="UNSENT"), dict(plan[0], state="DISPATCHED")]
    assert plan_recovery(plan, rows, **BOUND) == {
        "by_slot": ["DISPATCHED", "LEDGER_MISSING", "UNSENT"],
        "dispatchable": [2],
    }
    rows[1].update(state="UNSENT", saved_hash="a" * 64)
    assert plan_recovery(plan, rows, **BOUND) == {
        "by_slot": ["CONFLICT", "LEDGER_MISSING", "UNSENT"],
        "dispatchable": [],
    }


@pytest.mark.parametrize(
    "change",
    [
        {"database_id": "db-b"},
        {"plan_id": "experiment-b"},
        {"version": True},
        {"version": 2},
        {"slot": False},
        {"slot": 0.0},
        {"slot": 1},
        {"execution_key": "case-other"},
        {"execution_key": " "},
        {"request_hash": "0" * 64},
        {"request_hash": "bad"},
        {"state": "unknown"},
        {"saved_hash": ""},
        {"dispatched": True},
    ],
)
def test_mismatched_or_malformed_ledger(change):
    with pytest.raises(ValueError):
        plan_recovery([trial(0)], [{**trial(0), "state": "UNSENT", **change}], **BOUND)


@pytest.mark.parametrize("change", [{"version": 2}, {"version": True}, {"database_id": ""}])
def test_invalid_binding_even_if_all_sources_agree(change):
    row = {**trial(0), **change}
    with pytest.raises(ValueError):
        plan_recovery([row], [dict(row, state="UNSENT")], **{**BOUND, **change})


@pytest.mark.parametrize(
    "plan",
    [
        [],
        [trial(1)],
        [trial(0), dict(trial(1), slot=0)],
        [trial(0), dict(trial(1), execution_key="case-0")],
        [dict(trial(0), database_id="db-b")],
    ],
)
def test_invalid_frozen_plan(plan):
    with pytest.raises(ValueError):
        plan_recovery(plan, [], **BOUND)


def test_duplicate_ledger_row_even_when_identical():
    row = dict(trial(0), state="UNSENT")
    with pytest.raises(ValueError):
        plan_recovery([trial(0)], [row, row], **BOUND)
