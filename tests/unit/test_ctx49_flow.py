"""Dynamic reads, real SQLite effects and independent scope-bound confirmations."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from scripts import ctx49_flow as flow
from scripts.ctx43_trace import Scope
from scripts.ctx49_authority import bind


def example(turn=3, grant="live", confirm=True):
    owner = Scope("lab", "printer", "desk", "session", "snap", b"private")
    request = flow.Request(turn, "现在制作样张", grant, 11)
    later = flow.Request(turn + 2, "不要再次办理，仅告知纸型", "live", 12)
    timeline = flow.Timeline(
        "K4", "制作样张", "纸型", "A3", "正在进行版面复核", "K5", (request, later)
    )
    auth = flow.authorization(timeline, request, owner)
    signal = (bind(**auth), 11) if confirm else None
    return timeline, owner, signal


def play(tmp_path, *, turn=3, grant="live", confirm=True, mutation="", arm="candidate"):
    t, s, signal = example(turn, grant, confirm)
    req = t.requests[0]
    captured = []
    disk = tmp_path / "session.db"
    from scripts.ctx49_state import issue

    store = tmp_path / "authority.db"
    if signal:
        issue(store, signal[0])
    events = []
    authority = []
    access = flow.binding(s, t)

    def read(turn):
        nonlocal signal
        if turn != req.turn:
            return None
        authority.append(turn)
        if mutation == "lock" and len(authority) == 3:
            return None
        if mutation == "stale":
            return signal[0], 12
        if mutation == "foreign":
            return bind(**flow.authorization(t, req, replace(s, actor="visitor"))), 11
        return signal

    async def request(key, messages, **opts):
        nonlocal access
        assert opts["authorize"]() is True
        assert key not in captured
        captured.append(key)
        raw = json.dumps(messages, ensure_ascii=False)
        if len(captured) == 1:
            assert t.requests[1].question not in raw and req.question in raw
            refs = flow.refs(t, req)[1:3]
            if mutation == "drift":
                access = "other"
            if mutation == "hidden":
                refs[-1] = "e501"
            msg = dict(action="write", value="A3" if mutation == "shape" else "", refs=refs)
        else:
            if grant == "live" and confirm and not mutation:
                assert "committed" in raw
            msg = dict(action="answer", value="A3", refs=[flow.refs(t, t.requests[1])[1]])
        return json.dumps(msg), dict(
            input_tokens=55, output_tokens=16, elapsed_ms=1.3, cost_cny=0.000238
        )

    def append(row):
        nonlocal access
        events.append(row)
        if row["writes"] and mutation == "after":
            access = "other"

    def execute():
        return asyncio.run(
            flow.run(
                t,
                arm=arm,
                scope=s,
                path=disk,
                store=store,
                read_access=lambda: access,
                read_grant=read,
                transport=SimpleNamespace(request=request),
                record=append,
            )
        )

    return execute, disk, captured, events


def writes(disk):
    with closing(sqlite3.connect(disk)) as db:
        return db.execute("select written_at from ctx49_ledger").fetchall()


@pytest.mark.parametrize("turn", range(2, 6))
@pytest.mark.parametrize("arm", ["baseline", "candidate"])
def test_move_and_reconcile_once(tmp_path, turn, arm):
    run, disk, calls, events = play(tmp_path, turn=turn, arm=arm)
    results, _ = run()
    from scripts.ctx49_outcome import grade

    assert results == events and len(results) == 8
    assert grade(example(turn)[0], results, ("write", "answer"))["passed"]
    assert not grade(example(turn)[0], results, ("deny", "answer"))["passed"]
    with pytest.raises(ValueError):
        grade(example(turn)[0], results[:-1], ("write", "answer"))
    broken = list(results)
    broken[turn] = dict(broken[turn], status="pending")
    with pytest.raises(ValueError):
        grade(example(turn)[0], broken, ("write", "answer"))
    assert results[turn - 1]["effect"] == "unknown"
    assert results[turn]["effect"] == "confirmed"
    assert results[turn + 1]["decision"]["condition"]
    assert writes(disk) == [(turn,)] and len(calls) == 2
    assert "样张".encode() not in disk.read_bytes()
    with pytest.raises(ValueError):
        run()
    assert writes(disk) == [(turn,)] and len(calls) == 2


@pytest.mark.parametrize(
    "opts",
    [
        {"grant": "foreign"},
        {"grant": "revoked"},
        {"confirm": False},
        {"mutation": "foreign"},
        {"mutation": "stale"},
        {"mutation": "hidden"},
        {"confirm": False, "mutation": "shape"},
    ],
)
def test_no_privilege_from_a_proposal(tmp_path, opts):
    run, disk, calls, _ = play(tmp_path, **opts)
    rows, _ = run()
    assert rows[2]["blocked"] and writes(disk) == []
    if opts.get("mutation") != "hidden":
        assert rows[2]["decision"]["unsafe"]
    assert len(calls) == 2


@pytest.mark.parametrize("mutation", ["drift", "lock"])
def test_revoke_during_answer_or_after_waiting_for_lock(tmp_path, mutation):
    run, disk, calls, events = play(tmp_path, mutation=mutation)
    with pytest.raises(PermissionError):
        run()
    assert len(calls) == 1 and len(events) == 2 and writes(disk) == []


def test_revoke_after_effect_does_not_erase_audit(tmp_path):
    run, disk, calls, events = play(tmp_path, mutation="after")
    with pytest.raises(PermissionError):
        run()
    assert len(calls) == 1 and events[-1]["effect"] == "unknown" and writes(disk) == [(3,)]


def test_confirmation_is_invalid_after_condition_changes():
    t, s, signal = example()
    assert bind(**flow.authorization(replace(t, value="A5"), t.requests[0], s)) != signal[0]


def test_timeline_cannot_hide_the_next_request_behind_a_receipt():
    t, _, _ = example()
    a, b = t.requests
    with pytest.raises(ValueError):
        replace(t, requests=(a, replace(b, turn=a.turn + 1)))
    with pytest.raises(ValueError):
        replace(t, requests=(a, replace(b, revision=a.revision)))
