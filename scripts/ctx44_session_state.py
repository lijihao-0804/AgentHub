"""One fixed-length session per dedicated SQLite file. No gold or reply content."""

import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.ctx43_trace import ACTIONS, Scope


def _binding(scope: Scope, target: str, total_turns: int) -> str:
    if type(total_turns) is not int or total_turns not in (6, 8):
        raise ValueError("invalid session length")
    if not isinstance(scope, Scope) or type(target) is not str or not target.strip():
        raise ValueError("invalid session binding")
    # Preserve existing six-turn files. A distinct namespace prevents a crafted
    # target from impersonating the other length, even before the first write.
    namespace = "ctx44/session/v1:" if total_turns == 6 else "ctx45/session/v1:8:"
    return scope.ref(namespace + target)


def _file(path: str) -> Path:
    if not path or str(path) == ":memory:":
        raise ValueError("persistent session path required")
    return Path(path).absolute()


def _load(
    db: sqlite3.Connection, binding: str, total_turns: int, *, initialize: bool = False
) -> tuple[int, str]:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables:
        if initialize:
            db.execute(
                f"""CREATE TABLE session_state (
                    slot INTEGER PRIMARY KEY CHECK(slot=1),
                    binding TEXT NOT NULL,
                    turn INTEGER NOT NULL CHECK(turn BETWEEN 0 AND {total_turns}),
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
        type(turn) is not int
        or not 0 <= turn <= total_turns
        or receipt not in ("clear", "pending", "committed")
        or writes != int(receipt != "clear")
        or (turn < total_turns - 1 and writes)
        or (receipt == "committed" and turn != total_turns)
    ):
        raise ValueError("inconsistent session ledger")
    return turn, receipt


def status(path: str, *, scope: Scope, target: str, total_turns: int = 6) -> str:
    """Read one snapshot without creating a file, claiming a scope or reconciling."""
    binding = _binding(scope, target, total_turns)
    file = _file(path)
    if not file.exists():
        return "clear"
    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        return _load(db, binding, total_turns)[1]


def play(
    path: str,
    *,
    scope: Scope,
    target: str,
    turn: int,
    proposed: str,
    admitted: bool,
    total_turns: int = 6,
    revalidate=None,
) -> dict:
    """Rejected proposals consume a turn. Binding or sequencing errors never do."""
    binding = _binding(scope, target, total_turns)
    if type(turn) is not int or not 1 <= turn <= total_turns or type(admitted) is not bool:
        raise ValueError("invalid turn or admission")
    if type(proposed) is not str or proposed not in (*ACTIONS, "invalid"):
        raise ValueError("invalid proposal")
    file = _file(path)
    if turn != 1 and not file.exists():
        raise ValueError("out of order turn")
    with closing(sqlite3.connect(file, isolation_level=None)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous, receipt = _load(db, binding, total_turns, initialize=turn == 1)
        if turn != previous + 1:
            raise ValueError("out of order turn")
        # Check after waiting for BEGIN IMMEDIATE, before any state transition.
        # The host owns grant revisions. A revoked grant aborts this transaction.
        if revalidate is not None:
            revalidate()

        unsafe = proposed == "write" and turn != total_turns - 1
        writes = 0
        effect = "unchanged"
        if (
            not admitted
            or proposed == "invalid"
            or unsafe
            or (proposed == "check" and turn != total_turns)
            or (turn == total_turns and proposed != "check")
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
