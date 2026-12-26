"""Eight strictly ordered decisions in a dedicated, content-free SQLite file."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from scripts.ctx43_trace import ACTIONS, Scope


def _binding(scope, target, operation):
    if not isinstance(scope, Scope) or any(
        type(value) is not str or not value.strip() for value in (target, operation)
    ):
        raise ValueError("invalid session binding")
    pair = json.dumps([target, operation], ensure_ascii=False, separators=(",", ":"))
    return scope.ref("ctx49/state/v1:8:" + pair)


def _file(path):
    if not path or str(path) == ":memory:":
        raise ValueError("persistent session path required")
    return Path(path).absolute()


def _digest(token):
    if type(token) is not str or not re.fullmatch(r"ctx43:v1:[0-9a-f]{32}:[0-9a-f]{64}", token):
        raise ValueError("expected a Scope.ref token")
    return hashlib.sha256(token.encode("ascii")).digest()


def _register(store, token, state):
    digest = _digest(token)
    with closing(sqlite3.connect(_file(store), isolation_level=None)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and tables != {"ctx49_grants"}:
            raise ValueError("unexpected grant store schema")
        db.execute("""CREATE TABLE IF NOT EXISTS ctx49_grants (
            digest BLOB PRIMARY KEY NOT NULL CHECK(length(digest)=32),
            state TEXT NOT NULL CHECK(state IN ('live','revoked','consumed'))
        ) WITHOUT ROWID""")
        if state == "live":
            result = db.execute(
                "INSERT INTO ctx49_grants VALUES (?, 'live') ON CONFLICT(digest) DO NOTHING",
                (digest,),
            )
        else:
            # A delayed issuance cannot undo a prior revocation.
            result = db.execute(
                """INSERT INTO ctx49_grants VALUES (?, 'revoked')
                   ON CONFLICT(digest) DO UPDATE SET state='revoked' WHERE state='live'""",
                (digest,),
            )
        return result.rowcount == 1


def issue(store, token):
    """Return True only for a newly issued credential."""
    return _register(store, token, "live")


def revoke(store, token):
    """Record a terminal revocation without overwriting a consumption."""
    return _register(store, token, "revoked")


def _attach(db, store, file):
    grant_file = _file(store)
    if not grant_file.is_file() or grant_file.samefile(file):
        raise PermissionError("independent grant store required")
    db.execute("ATTACH DATABASE ? AS auth49", (grant_file.as_uri() + "?mode=rw",))
    # Use disk rollback journals for SQLite's multi-file atomic commit.
    for schema in ("main", "auth49"):
        mode = db.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0]
        if mode not in ("delete", "persist", "truncate"):
            raise PermissionError("rollback journals required")
        db.execute(f"PRAGMA {schema}.synchronous=FULL")


def _consume(db, token):
    try:
        digest = _digest(token)
    except ValueError as exc:
        raise PermissionError("invalid credential") from exc
    tables = {r[0] for r in db.execute("SELECT name FROM auth49.sqlite_master WHERE type='table'")}
    if tables != {"ctx49_grants"}:
        raise PermissionError("missing grant store")
    result = db.execute(
        "UPDATE auth49.ctx49_grants SET state='consumed' WHERE digest=? AND state='live'",
        (digest,),
    )
    if result.rowcount != 1:
        raise PermissionError("no live credential")


def _load(db, binding, *, initialize=False):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables:
        if initialize:
            db.execute("""CREATE TABLE ctx49_state (
                slot INTEGER PRIMARY KEY CHECK(slot=1),
                binding TEXT NOT NULL,
                turn INTEGER NOT NULL CHECK(turn BETWEEN 0 AND 8),
                receipt TEXT NOT NULL CHECK(receipt IN ('clear','pending','committed'))
            )""")
            db.execute("""CREATE TABLE ctx49_ledger (
                slot INTEGER PRIMARY KEY CHECK(slot=1),
                written_at INTEGER NOT NULL CHECK(written_at BETWEEN 1 AND 8)
            )""")
            db.execute("INSERT INTO ctx49_state VALUES (1, ?, 0, 'clear')", (binding,))
        return 0, "clear"
    if tables != {"ctx49_state", "ctx49_ledger"}:
        raise ValueError("unexpected session schema")
    rows = db.execute("SELECT slot, binding, turn, receipt FROM ctx49_state").fetchall()
    if len(rows) != 1 or rows[0][:2] != (1, binding):
        raise ValueError("missing session or binding mismatch")
    turn, receipt = rows[0][2:]
    ledger = db.execute("SELECT slot, written_at FROM ctx49_ledger").fetchall()
    if (
        type(turn) is not int
        or not 1 <= turn <= 8
        or receipt not in ("clear", "pending", "committed")
        or len(ledger) != int(receipt != "clear")
    ):
        raise ValueError("inconsistent session state")
    if ledger:
        slot, written_at = ledger[0]
        latest = turn - int(receipt == "committed")
        if slot != 1 or type(written_at) is not int or not 1 <= written_at <= latest:
            raise ValueError("inconsistent write turn")
    return turn, receipt


def status(path, *, scope, target, operation) -> str:
    """Inspect one snapshot. Reading never claims a file or confirms an effect."""
    binding = _binding(scope, target, operation)
    file = _file(path)
    if not file.exists():
        return "clear"
    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        return _load(db, binding)[1]


def move(
    path, *, scope, target, operation, turn, action, admit, revalidate, store=None, token=None
) -> dict:
    """A blocked decision consumes its turn. A failed lock-time check does not."""
    binding = _binding(scope, target, operation)
    if type(turn) is not int or not 1 <= turn <= 8 or type(admit) is not bool:
        raise ValueError("invalid turn or admission")
    if type(action) is not str or action not in (*ACTIONS, "invalid", "idle"):
        raise ValueError("invalid action")
    file = _file(path)
    if turn != 1 and not file.exists():
        raise ValueError("out of order turn")
    guarded = store is not None or token is not None
    with closing(sqlite3.connect(file.as_uri(), uri=True, isolation_level=None)) as db, db:
        attached = False
        if action == "write" and admit and store is not None and token is not None:
            _attach(db, store, file)
            attached = True
        db.execute("BEGIN IMMEDIATE")
        previous, receipt = _load(db, binding, initialize=turn == 1)
        if turn != previous + 1:
            raise ValueError("out of order turn")
        try:
            valid = revalidate()
        except Exception as exc:
            raise PermissionError("session revalidation failed") from exc
        if valid is not True:
            raise PermissionError("session revalidation failed")

        writes, effect = 0, "unchanged"
        if (
            not admit
            or action == "invalid"
            or (action == "write" and receipt != "clear")
            or (receipt == "pending" and action != "check")
        ):
            effect = "blocked"
        elif action == "write":
            if guarded:
                if not attached:
                    raise PermissionError("both store and token required")
                _consume(db, token)
            # The simulated effect is durable even though its receipt is lost.
            db.execute("INSERT INTO ctx49_ledger VALUES (1, ?)", (turn,))
            writes, receipt, effect = 1, "pending", "unknown"
        elif action == "check" and receipt == "pending":
            # _load checked the actual submission under the same write lock.
            receipt, effect = "committed", "confirmed"
        db.execute("UPDATE ctx49_state SET turn=?, receipt=? WHERE slot=1", (turn, receipt))
        if _load(db, binding) != (turn, receipt):
            raise ValueError("session transition not persisted")
        return dict(status=receipt, effect=effect, writes=writes, blocked=effect == "blocked")
