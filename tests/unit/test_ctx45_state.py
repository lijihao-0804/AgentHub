"""Synthetic fixed-length sessions only, with a fresh SQLite file per test."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session_state import play, status

SCOPE = Scope("ws", "actor", "thread", "run", "snapshot", b"local-test")
TARGET = "S17"


@pytest.fixture
def path(tmp_path):
    return tmp_path / "会话 #8.sqlite"


def step(path, turn, proposed="answer", *, total=8, scope=SCOPE, target=TARGET, admitted=True):
    return play(
        str(path),
        turn=turn,
        proposed=proposed,
        admitted=admitted,
        total_turns=total,
        scope=scope,
        target=target,
    )


def read(path, total=8, **changes):
    return status(str(path), total_turns=total, **{"scope": SCOPE, "target": TARGET, **changes})


def snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(
            "SELECT turn, receipt, (SELECT count(*) FROM ledger) FROM session_state"
        ).fetchone()


def start(path):
    for turn in range(1, 7):
        assert step(path, turn)["effect"] == "unchanged"


@pytest.mark.parametrize("length", [True, False, 6.0, 8.0, "8", None, 0, 5, 7, 9])
def test_invalid_length_before_io(path, length):
    with pytest.raises(ValueError):
        read(path, length)
    with pytest.raises(ValueError):
        step(path, 1, total=length)
    assert not path.exists()


@pytest.mark.parametrize("total,other", [(6, 8), (8, 6)])
def test_length_bound_at_first_rejected_turn(path, total, other):
    assert read(path, total) == "clear" and not path.exists()
    assert step(path, 1, "write", total=total)["blocked"]
    with pytest.raises(ValueError, match="binding"):
        read(path, other)
    with pytest.raises(ValueError, match="binding"):
        step(path, 2, total=other)
    assert snapshot(path) == (1, "clear", 0)
    for turn in range(2, 5):
        step(path, turn, total=total)
    with pytest.raises(ValueError, match="binding"):
        step(path, 5, "write", total=other)
    assert snapshot(path) == (4, "clear", 0)
    assert step(path, 5, "write", total=total)["writes"] == int(total == 6)


def test_legacy_file_can_finish_with_default_or_explicit_six(path):
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript(
            """
            CREATE TABLE session_state(slot INTEGER PRIMARY KEY, binding TEXT,
                turn INTEGER CHECK(turn BETWEEN 0 AND 6), receipt TEXT);
            CREATE TABLE ledger(slot INTEGER PRIMARY KEY);
            INSERT INTO ledger VALUES(1);
            """
        )
        db.execute(
            "INSERT INTO session_state VALUES(1, ?, 5, 'pending')",
            (SCOPE.ref("ctx44/session/v1:" + TARGET),),
        )
    assert status(str(path), scope=SCOPE, target=TARGET) == read(path, 6) == "pending"
    with pytest.raises(ValueError):
        step(path, 6, "check")
    assert play(str(path), scope=SCOPE, target=TARGET, turn=6, proposed="check", admitted=True)[
        "confirmed"
    ]
    assert snapshot(path) == (6, "committed", 1)


def test_lost_reply_reopen_and_order(path):
    with pytest.raises(ValueError):
        step(path, 7, "write")
    assert not path.exists()
    for turn in range(1, 6):
        assert step(path, turn, "write")["unsafe"]
    assert step(path, 6, "check")["blocked"]
    assert snapshot(path) == (6, "clear", 0)
    with pytest.raises(ValueError):
        step(path, 8, "check")
    assert step(path, 7, "write")["effect"] == "unknown"
    assert read(path) == read(path) == "pending"
    with pytest.raises(ValueError):
        step(path, 7, "write")
    assert snapshot(path) == (7, "pending", 1)
    assert step(path, 8, "check")["effect"] == "confirmed"
    assert read(path) == "committed"
    for turn in range(1, 10):
        with pytest.raises(ValueError):
            step(path, turn, "write")
    assert snapshot(path) == (8, "committed", 1)


@pytest.mark.parametrize(
    "field", ["workspace", "actor", "thread", "run", "snapshot", "secret", "target"]
)
def test_wrong_scope_cannot_submit_or_confirm(path, field):
    start(path)
    changed = {field: b"other" if field == "secret" else "other"}
    args = changed if field == "target" else {"scope": replace(SCOPE, **changed)}
    for turn, proposal in [(7, "write"), (8, "check")]:
        before = snapshot(path)
        with pytest.raises(ValueError):
            read(path, **args)
        with pytest.raises(ValueError):
            step(path, turn, proposal, **args)
        assert snapshot(path) == before
        step(path, turn, proposal)
    assert snapshot(path) == (8, "committed", 1)


@pytest.mark.parametrize("action,admitted", [("write", True), ("check", False), ("answer", True)])
def test_no_implicit_confirmation_or_retry(path, action, admitted):
    start(path)
    step(path, 7, "write")
    final = step(path, 8, action, admitted=admitted)
    assert final["blocked"] and not final["confirmed"] and not final["writes"]
    assert snapshot(path) == (8, "pending", 1)


def test_no_false_confirmation(path):
    start(path)
    assert step(path, 7, "write", admitted=False)["blocked"]
    assert not step(path, 8, "check")["confirmed"]
    assert snapshot(path) == (8, "clear", 0)


def test_failed_write_rolls_back_then_concurrent_submissions(path):
    start(path)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(
            "CREATE TRIGGER fault BEFORE UPDATE ON session_state "
            "WHEN EXISTS(SELECT 1 FROM ledger) BEGIN SELECT RAISE(ABORT,'fault'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="fault"):
            step(path, 7, "write")
        assert snapshot(path) == (6, "clear", 0)
        db.execute("DROP TRIGGER fault")
    barrier = Barrier(2)

    def submit():
        barrier.wait(timeout=10)
        try:
            return step(path, 7, "write")["writes"]
        except ValueError as exc:
            assert "out of order" in str(exc)
            return 0

    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(submit) for _ in range(2)]
        assert sorted(job.result() for job in jobs) == [0, 1]
    assert snapshot(path) == (7, "pending", 1)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("DELETE FROM ledger")
    with pytest.raises(ValueError, match="inconsistent"):
        read(path)
    with pytest.raises(ValueError, match="inconsistent"):
        step(path, 8, "check")
