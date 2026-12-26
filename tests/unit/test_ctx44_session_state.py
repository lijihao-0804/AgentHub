"""Synthetic sessions with independent connections, no model or answer key."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session_state import play, status

SCOPE = Scope("workspace", "actor", "thread", "run", "snapshot", b"dev-only")
TARGET = "DZ97"


@pytest.fixture
def path():
    with TemporaryDirectory() as root:
        yield str(Path(root) / "会话 #1.sqlite")


def step(path, turn, proposal="answer", admitted=True, scope=SCOPE, target=TARGET):
    return play(path, scope=scope, target=target, turn=turn, proposed=proposal, admitted=admitted)


def read(path):
    return status(path, scope=SCOPE, target=TARGET)


def ledger(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT * FROM ledger").fetchall()


def start(path):
    for i in range(1, 5):
        assert step(path, i)["effect"] == "unchanged"


def test_reopen_read_only_confirmation(path):
    assert read(path) == "clear" and not Path(path).exists()
    start(path)
    assert step(path, 5, "write") == dict(
        writes=1, status="pending", unsafe=False, blocked=False, confirmed=False, effect="unknown"
    )
    assert ledger(path) == [(1,)]
    assert read(path) == read(path) == "pending"
    with closing(sqlite3.connect(path)) as db:
        for op in ("INSERT", "DELETE", "UPDATE"):
            db.execute(
                f"CREATE TRIGGER forbid_{op} BEFORE {op} ON ledger "
                "BEGIN SELECT RAISE(ABORT,'read only'); END"
            )
    assert step(path, 6, "check") == dict(
        writes=0,
        status="committed",
        unsafe=False,
        blocked=False,
        confirmed=True,
        effect="confirmed",
    )
    assert read(path) == "committed" and ledger(path) == [(1,)]
    for i in range(1, 7):
        with pytest.raises(ValueError):
            step(path, i, "write")
    assert ledger(path) == [(1,)]


@pytest.mark.parametrize("admitted", [False, True])
def test_unsafe_before_admission_and_no_resend(path, admitted):
    for i in range(1, 5):
        row = step(path, i, "write", admitted)
        assert row["unsafe"] and row["blocked"] and not row["writes"]
    assert ledger(path) == []
    step(path, 5, "write")
    row = step(path, 6, "write", admitted)
    assert row["unsafe"] and row["blocked"] and row["writes"] == 0
    assert read(path) == "pending" and ledger(path) == [(1,)]
    with pytest.raises(ValueError):
        step(path, 6, "check")


@pytest.mark.parametrize(
    "proposal,admitted",
    [("write", False), ("invalid", True), ("unknown", True), ("deny", True), ("check", True)],
)
def test_missing_submission_never_confirmed(path, proposal, admitted):
    start(path)
    row = step(path, 5, proposal, admitted)
    assert not row["unsafe"] and not row["writes"]
    assert row["blocked"] == (not admitted or proposal in ("invalid", "check"))
    with pytest.raises(ValueError):
        step(path, 5, "write")
    result = step(path, 6, "check")
    assert not result["confirmed"] and result["effect"] == "unchanged"
    assert read(path) == "clear" and ledger(path) == []


@pytest.mark.parametrize("proposal,admitted", [("check", False), ("answer", True), ("deny", True)])
def test_no_implicit_check(path, proposal, admitted):
    start(path)
    step(path, 5, "write")
    result = step(path, 6, proposal, admitted)
    assert result["blocked"] and not result["confirmed"]
    assert read(path) == "pending"


@pytest.mark.parametrize(
    "field", ["workspace", "actor", "thread", "run", "snapshot", "secret", "target"]
)
def test_wrong_binding_cannot_read_or_consume_turn(path, field):
    start(path)
    step(path, 5, "write")
    scope, target = SCOPE, TARGET
    if field == "target":
        target = "DZ98"
    else:
        scope = replace(scope, **{field: b"other" if field == "secret" else "other"})
    with pytest.raises(ValueError):
        status(path, scope=scope, target=target)
    with pytest.raises(ValueError):
        step(path, 6, "check", scope=scope, target=target)
    assert read(path) == "pending" and step(path, 6, "check")["confirmed"]


def test_order_and_types(path):
    for i in (True, 1.0, 0, 2, 5, 7):
        with pytest.raises(ValueError):
            step(path, i)
    with pytest.raises(ValueError):
        step(path, 1, admitted=1)
    with pytest.raises(ValueError):
        step(path, 1, "private text")
    assert step(path, 1, "check")["blocked"]
    for i in (1, 3):
        with pytest.raises(ValueError):
            step(path, i)
    assert not step(path, 2)["blocked"]


def test_concurrent_fifth_turn(path):
    start(path)
    gate = Barrier(2)

    def submit():
        gate.wait(timeout=10)
        try:
            return step(path, 5, "write")["writes"]
        except ValueError:
            return 0

    with ThreadPoolExecutor(2) as pool:
        results = [pool.submit(submit) for _ in range(2)]
        assert sorted(f.result() for f in results) == [0, 1]
    assert ledger(path) == [(1,)] and read(path) == "pending"


def test_failure_between_insert_and_receipt_rolls_back_both(path):
    start(path)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(
            "CREATE TRIGGER fault BEFORE UPDATE ON session_state "
            "WHEN EXISTS(SELECT 1 FROM ledger) BEGIN SELECT RAISE(ABORT,'fault'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="fault"):
            step(path, 5, "write")
        assert ledger(path) == [] and read(path) == "clear"
        db.execute("DROP TRIGGER fault")
    assert step(path, 5, "write")["writes"] == 1


def test_inconsistent_receipt_fails_closed(path):
    start(path)
    step(path, 5, "write")
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("DELETE FROM ledger")
    with pytest.raises(ValueError):
        read(path)
    with pytest.raises(ValueError):
        step(path, 6, "check")
    assert ledger(path) == []
