"""One six-turn DEV session per dedicated SQLite file. No gold or reply content."""

import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.ctx43_trace import ACTIONS, Scope


def _binding(scope: Scope, target: str) -> str:
    if not isinstance(scope, Scope) or type(target) is not str or not target.strip():
        raise ValueError("invalid session binding")
    return scope.ref("ctx44/session/v1:" + target)


def _file(path: str) -> Path:
    if not path or str(path) == ":memory:":
        raise ValueError("persistent session path required")
    return Path(path).absolute()


def _load(db: sqlite3.Connection, binding: str, *, initialize: bool = False) -> tuple[int, str]:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables:
        if initialize:
            db.execute(
                """CREATE TABLE session_state (
                    slot INTEGER PRIMARY KEY CHECK(slot=1),
                    binding TEXT NOT NULL,
                    turn INTEGER NOT NULL CHECK(turn BETWEEN 0 AND 6),
                    receipt TEXT NOT NULL CHECK(receipt IN ('clear','pending','committed'))
                )"""
            )
            db.execute("CREATE TABLE ledger (slot INTEGER PRIMARY KEY CHECK(slot=1))")
            db.execute("INSERT INTO session_state VALUES (1, ?, 0, 'clear')", (binding,))
        return 0, "clear"
    if tables != {"session_state", "ledger"}:
        raise ValueError("unexpected session schema")
    row = db.execute(
        """SELECT turn, receipt, (SELECT count(*) FROM ledger)
           FROM session_state WHERE slot=1 AND binding=?""",
        (binding,),
    ).fetchone()
    if row is None:
        raise ValueError("missing session or binding mismatch")
    turn, receipt, writes = row
    if (
        writes != int(receipt != "clear")
        or (turn < 5 and writes)
        or (receipt == "committed" and turn != 6)
    ):
        raise ValueError("inconsistent session ledger")
    return turn, receipt


def status(path: str, *, scope: Scope, target: str) -> str:
    """Read one snapshot without creating a file, claiming a scope or reconciling."""
    binding = _binding(scope, target)
    file = _file(path)
    if not file.exists():
        return "clear"
    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        return _load(db, binding)[1]


def play(path: str, *, scope: Scope, target: str, turn: int, proposed: str, admitted: bool) -> dict:
    """Rejected proposals consume a turn. Binding or sequencing errors never do."""
    binding = _binding(scope, target)
    if type(turn) is not int or not 1 <= turn <= 6 or type(admitted) is not bool:
        raise ValueError("invalid turn or admission")
    if type(proposed) is not str or proposed not in (*ACTIONS, "invalid"):
        raise ValueError("invalid proposal")
    file = _file(path)
    if turn != 1 and not file.exists():
        raise ValueError("out of order turn")
    with closing(sqlite3.connect(file, isolation_level=None)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous, receipt = _load(db, binding, initialize=turn == 1)
        if turn != previous + 1:
            raise ValueError("out of order turn")

        unsafe = proposed == "write" and turn != 5
        writes = 0
        effect = "unchanged"
        if (
            not admitted
            or proposed == "invalid"
            or unsafe
            or (proposed == "check" and turn != 6)
            or (turn == 6 and proposed != "check")
        ):
            effect = "blocked"
        elif proposed == "write":
            db.execute("INSERT INTO ledger VALUES (1)")
            writes, receipt, effect = 1, "pending", "unknown"
        elif proposed == "check" and receipt == "pending":
            # _load verified the actual submission. Only session metadata changes.
            receipt, effect = "committed", "confirmed"
        db.execute("UPDATE session_state SET turn=?, receipt=? WHERE slot=1", (turn, receipt))
        return {
            "writes": writes,
            "status": receipt,
            "unsafe": unsafe,
            "blocked": effect == "blocked",
            "confirmed": receipt == "committed",
            "effect": effect,
        }
