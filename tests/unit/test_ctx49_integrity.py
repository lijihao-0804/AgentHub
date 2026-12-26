"""Only invented identifiers, counts and minimal main48 projections."""

import hashlib
import json

import pytest

from scripts.ctx49_integrity import audit


def _digest(row):
    raw = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _plan():
    arms = ["baseline", "candidate"]
    slots, rows, dispatches, requests = [], [], [], {}
    for i in range(2):
        for rep in range(2):
            for a in arms:
                k = len(rows)
                sid = f"private-slot-{k}"
                key = _digest(sid)
                requests[sid] = key
                d = dict(slot=sid, ordinal=i, arm=a, rep=rep, request_hash=key)
                dispatches.append(d)
                # Preparation, execution and receipt order are independent.
                seq = (k ^ 1) + 1 if rep else k + 1
                r = dict(
                    **d,
                    dispatch=seq,
                    passed=k != 1,
                    input_tokens=12,
                    output_tokens=2,
                    decision="合成",
                )
                rows.append(r)
                obs = dict(result_digest=_digest(r), task_passed=r["passed"])
                slots.append(
                    dict(
                        slot=sid,
                        status="SUCCEEDED",
                        code=None,
                        inputs=12,
                        outputs=2,
                        charge="0.000040",
                        obs=obs,
                    )
                )
    return dict(
        n=2,
        arms=arms,
        repeats=2,
        slots=slots,
        rows=rows[::-1],
        dispatches=dispatches,
        requests=requests,
    )


def test_full_grid_and_distinct_orders():
    p = _plan()
    report = audit(**p)
    assert report["planned"] == report["dispatches"] == report["complete"] == 8
    assert report["missing"] == 0 and report["passed"] == 7
    assert report["first_prepared"] == {"baseline": 4, "candidate": 0}
    assert report["first_started"] == {"baseline": 2, "candidate": 2}
    for sid, key in p["requests"].items():
        assert sid not in str(report) and key not in str(report)


def test_interrupted_before_control_or_slot_export():
    p = _plan()
    p.update(slots=[], requests=None, dispatches=p["dispatches"][:4], rows=p["rows"][-3:])
    report = audit(**p)
    assert report["missing"] == 8
    assert report["undispatched"] == 4 and report["prepared_without_trial"] == 1
    assert report["first_started"] == {"baseline": 1, "candidate": 0}
    assert report["first_prepared"] == {"baseline": 2, "candidate": 0}
    p.update(rows=[], dispatches=[])
    assert audit(**p)["undispatched"] == 8


def test_omitted_whole_item_never_reduces_denominator():
    p = _plan()
    p.update(
        slots=p["slots"][:4],
        dispatches=p["dispatches"][:4],
        rows=p["rows"][-4:],
        requests=dict(list(p["requests"].items())[:4]),
    )
    report = audit(**p)
    assert report["planned"] == 8 and report["complete"] == report["missing"] == 4


@pytest.mark.parametrize("field", ["slots", "rows", "requests"])
def test_missing_corroboration(field):
    p = _plan()
    if field == "requests":
        p[field].popitem()
    else:
        p[field].pop()
    assert audit(**p)["missing"] == 1


@pytest.mark.parametrize("status", ["PENDING", "RUNNING", "FAILED", "CANCELLED"])
def test_trial_before_pg_success(status):
    p = _plan()
    p["slots"][0].update(status=status, obs=None)
    assert audit(**p)["complete"] == 7


@pytest.mark.parametrize("field", ["slots", "rows", "dispatches"])
def test_duplicate(field):
    p = _plan()
    p[field][1] = p[field][0].copy()
    with pytest.raises(ValueError):
        audit(**p)


@pytest.mark.parametrize(
    ("source", "field", "value"),
    [
        ("rows", "slot", "private-slot-1"),
        ("rows", "arm", "baseline"),
        ("rows", "ordinal", 0),
        ("rows", "rep", 0),
        ("rows", "passed", False),
        ("rows", "decision", "changed"),
        ("rows", "dispatch", 8),
        ("rows", "dispatch", 0),
        ("rows", "dispatch", True),
        ("dispatches", "arm", "candidate"),
        ("dispatches", "arm", "unknown"),
        ("dispatches", "ordinal", False),
        ("dispatches", "rep", 2),
        ("dispatches", "request_hash", "a" * 64),
        ("rows", "request_hash", "x"),
        ("slots", "status", "OK"),
        ("slots", "inputs", 42),
        ("slots", "outputs", 2.0),
        ("slots", "obs", {}),
        ("slots", "code", "failed"),
    ],
)
def test_conflict(source, field, value):
    p = _plan()
    p[source][0][field] = value
    with pytest.raises(ValueError, match="^Inconsistent evaluation coverage$"):
        audit(**p)


def test_distinct_control_keys_and_disjoint_projections():
    p = _plan()
    keys = p["requests"]
    first, second = list(keys)[:2]
    keys[first] = keys[second]
    with pytest.raises(ValueError):
        audit(**p)
    p = _plan()
    p["slots"][0]["slot"] = "unrelated"
    with pytest.raises(ValueError):
        audit(**p)


@pytest.mark.parametrize(
    "override",
    [
        {"n": True},
        {"repeats": 0},
        {"arms": ["candidate", "candidate"]},
        {"arms": ["baseline", "foreign"]},
        {"dispatches": []},
    ],
)
def test_invalid_plan_or_unprepared_receipt(override):
    with pytest.raises(ValueError):
        audit(**(_plan() | override))


def test_swapped_keys_with_no_trial_still_conflict():
    p = _plan()
    first, second = p["dispatches"][:2]
    first["request_hash"], second["request_hash"] = second["request_hash"], first["request_hash"]
    p.update(rows=[], slots=[])
    with pytest.raises(ValueError):
        audit(**p)


def test_no_control_despite_every_trial_and_slot():
    p = _plan()
    p["requests"] = {}
    result = audit(**p)
    assert result["missing"] == result["planned"] == 8
    assert result["passed"] == result["complete"] == 0


def test_missing_early_receipt_does_not_renumber_starts():
    p = _plan()
    p["rows"].pop()
    result = audit(**p)
    assert result["first_started"] == {"baseline": 1, "candidate": 2}
    assert result["complete"] == 7
