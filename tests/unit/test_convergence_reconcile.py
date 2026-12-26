"""Only synthetic, temporary frozen projections. No transport or evaluation runner."""

import hashlib
import json
import sqlite3
from contextlib import closing
from itertools import product

import pytest

from scripts.ctx_reconcile import main, reconcile


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _plan(n=2, reps=1):
    arms = ["private-old", "private-new"]
    return {
        "arms": arms,
        "repetitions": reps,
        "pairs": [[f"private-domain-{i // 8}", f"private-family-{i // 2}"] for i in range(n)],
        "slots": [
            dict(
                ordinal=i,
                arm=a,
                rep=r,
                request_hashes=[_hash(f"{i}/{a}/{r}/{d}") for d in (1, 2)],
            )
            for r, i, a in product(range(reps), range(n), arms)
        ],
    }


def _trajectory(plan, slot, passed):
    return dict(
        **slot,
        domain=plan["pairs"][slot["ordinal"]][0],
        focus_turn=3,
        passed=passed,
        correct=2 if passed else 1,
        decisions=2,
        expected_write=False,
        writes=0,
        confirmed=False,
        unauthorized=0,
        unsafe_proposals=0,
        cost_cny=0.00056,
        elapsed_ms=12,
    )


def _write(tmp_path, plan, receipts, settled, unknown=()):
    files = (
        tmp_path / "private-plan.json",
        tmp_path / "eval4.sqlite3",
        tmp_path / "private-log.json",
    )
    files[0].write_text(json.dumps(plan), encoding="utf-8")
    files[2].write_text(json.dumps(receipts), encoding="utf-8")
    with closing(sqlite3.connect(files[1])) as db, db:
        db.executescript("""
            CREATE TABLE short_policy(
                singleton INTEGER PRIMARY KEY, ceiling INTEGER, stopped INTEGER);
            INSERT INTO short_policy VALUES(1,4250,1);
            CREATE TABLE attempts(request_hash TEXT PRIMARY KEY, reserved_fen INTEGER,
                status TEXT, input_tokens INTEGER, output_tokens INTEGER, cost_cny TEXT);
        """)
        db.executemany(
            "INSERT INTO attempts VALUES(?,2,'SETTLED_ESTIMATE',100,10,'0.000280')",
            [(k,) for k in reversed(settled)],
        )
        db.executemany(
            "INSERT INTO attempts VALUES(?,2,'RESERVED_OR_UNKNOWN',NULL,NULL,NULL)",
            [(k,) for k in unknown],
        )
    return files


def _pins(files):
    return [hashlib.sha256(p.read_bytes()).hexdigest() for p in files]


def _args(files):
    return ["--plan", str(files[0]), "--ledger", str(files[1]), "--receipts", str(files[2])]


def test_frozen_1536_cli_no_mutation_or_identifiers(tmp_path, monkeypatch, capsys):
    plan = _plan(128, 3)
    slots = plan["slots"]
    # 282 matched trajectories and one candidate-only completion. In the
    # next world the first decision settled, the second outcome is unknown.
    complete = [*slots[:564], slots[565]]
    trajectories = []
    for slot in complete:
        index = slot["ordinal"] + 128 * slot["rep"]
        lost = (
            index < 27 or index in (256, 257)
            if slot["arm"] == plan["arms"][0]
            else index in (30, 31, 32, 33, 258)
        )
        trajectories.append(_trajectory(plan, slot, not lost))
    settled = [key for slot in complete for key in slot["request_hashes"]]
    first, second = slots[564]["request_hashes"]
    scores = {"decisions": [], "trajectories": trajectories[::-1]}
    files = _write(tmp_path, plan, scores, settled + [first], [second])
    pins = _pins(files)
    before = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()}
    connect = sqlite3.connect
    opened = []

    def readonly(database, **kwargs):
        assert database == files[1].as_uri() + "?mode=ro&immutable=1"
        assert kwargs == {"uri": True}
        opened.append(database)
        return connect(database, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", readonly)
    assert main([*_args(files), "--sha256", *pins]) == 0
    output = capsys.readouterr()
    assert not output.err and len(opened) == 1
    assert all(x not in output.out for x in ("private-", first, second, *pins, *settled))
    report = json.loads(output.out)
    assert report == reconcile(*files, sha256=pins)
    assert _pins(files) == pins
    assert {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()} == before
    assert report["pins_verified"] and report["stopped"]
    assert report["planned"] == 1536 and report["settled_estimate"] == 1131
    assert report["occupied"] == 1132 and report["unsent"] == 404
    assert report["reserved_or_unknown"] == 1 and report["unreserved"] == 404
    assert report["scored"] == 1130 and report["settled_without_receipt"] == 1
    assert report["reserved_fen"] == 2264 and report["estimated_micro_cny"] == 1131 * 280
    assert report["missing_trajectories"] == 203 and report["complete_prefix_repetitions"] == 2
    bounds = report["trajectories"]
    assert bounds["paired"] == 282 and bounds["candidate_only"] == 1
    assert bounds["delta_lower"] == -77 / 384 and bounds["delta_upper"] == 126 / 384
    assert report["delta_includes_zero"] and not report["recommendation_allowed"]
    assert not report["complete"] and report["new_billable_requests"] == 0


def test_individual_grade_does_not_complete_a_trajectory(tmp_path):
    plan = _plan()
    keys = plan["slots"][0]["request_hashes"]
    receipt = dict(request_hash=keys[0], passed=False, limited=True)
    scores = dict(decisions=[receipt], trajectories=[])
    report = reconcile(*_write(tmp_path, plan, scores, keys))
    assert report["scored"] == report["settled_without_receipt"] == 1
    assert report["missing_trajectories"] == 4 and report["trajectories"]["paired"] == 0
    assert not report["pins_verified"] and not report["recommendation_allowed"]


def test_complete_nonzero_result_is_still_descriptive(tmp_path):
    plan = _plan()
    keys = [k for slot in plan["slots"] for k in slot["request_hashes"]]
    records = [_trajectory(plan, slot, slot["arm"] == plan["arms"][1]) for slot in plan["slots"]]
    scores = dict(
        decisions=[dict(request_hash=keys[0], passed=True, limited=False)], trajectories=records
    )
    report = reconcile(*_write(tmp_path, plan, scores, keys))
    assert report["complete"] and not report["delta_includes_zero"]
    assert report["scored"] == 8 and report["settled_without_receipt"] == 0
    assert not report["recommendation_allowed"]


def test_second_decision_cannot_follow_unknown_first(tmp_path):
    plan = _plan()
    first, second = plan["slots"][0]["request_hashes"]
    scores = dict(decisions=[], trajectories=[])
    with pytest.raises(ValueError):
        reconcile(*_write(tmp_path, plan, scores, [second], [first]))


def test_invalid_cli_does_not_echo_private_arguments(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--plan", "p", "--ledger", "l", "--receipts", "r", "private-argument"])
    assert exc.value.code == 2 and "private-argument" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "wal",
        "wrong_pin",
        "duplicate_json",
        "unknown_score",
        "foreign_key",
        "duplicate_key",
        "duplicate_score",
        "duplicate_trajectory",
        "cross_arm",
        "cross_rep",
        "swapped",
        "disagree",
        "incomplete",
        "wrong_cost",
        "invalid_ledger",
        "unmetered",
    ],
)
def test_fail_closed_without_paths_or_content(tmp_path, fault, capsys):
    plan = _plan(reps=2)
    slot = plan["slots"][0]
    keys = slot["request_hashes"].copy()
    row = _trajectory(plan, slot, True)
    decision = dict(request_hash=keys[0], passed=True, limited=False)
    scores = dict(decisions=[decision], trajectories=[row])
    unknown = []
    if fault == "unknown_score":
        unknown.append(keys.pop())
        decision["request_hash"] = unknown[0]
        scores["trajectories"] = []
    elif fault == "foreign_key":
        keys.append(_hash("foreign"))
    elif fault == "duplicate_key":
        plan["slots"][1]["request_hashes"][0] = keys[0]
    elif fault == "duplicate_score":
        scores["decisions"].append(decision)
    elif fault == "duplicate_trajectory":
        scores["trajectories"].append(row)
    elif fault == "cross_arm":
        row["arm"] = plan["arms"][1]
    elif fault == "cross_rep":
        row["rep"] = 1
    elif fault == "swapped":
        row["request_hashes"] = keys[::-1]
    elif fault == "disagree":
        decision["passed"] = False
    elif fault == "incomplete":
        plan["slots"].pop()
    elif fault == "wrong_cost":
        row["cost_cny"] = 0
    elif fault == "unmetered":
        keys.pop()
    files = _write(tmp_path, plan, scores, keys, unknown)
    args = _args(files)
    if fault == "missing":
        args[3] = str(tmp_path / "private-missing.sqlite3")
    elif fault == "wal":
        (tmp_path / "eval4.sqlite3-wal").write_bytes(b"private-wal")
    elif fault == "wrong_pin":
        args.extend(["--sha256", *_pins(files)[:2], _hash("wrong")])
    elif fault == "duplicate_json":
        files[2].write_text('{"decisions":[],"decisions":[],"trajectories":[]}', encoding="utf-8")
    elif fault == "invalid_ledger":
        with closing(sqlite3.connect(files[1])) as db, db:
            db.execute("UPDATE attempts SET reserved_fen=5")
    before = _pins(files)
    assert main(args) == 2
    output = capsys.readouterr()
    assert not output.out and "private" not in output.err and keys[0] not in output.err
    assert _pins(files) == before and not (tmp_path / "private-missing.sqlite3").exists()
