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

    # A pending receipt can survive blocked turns. Bind its original submission
    # independently of the ledger, along with the exact state of this snapshot.
    def bind(turn, receipt, written_at):
        payload = json.dumps(
            [target, operation, turn, receipt, written_at],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return scope.ref("ctx49/state/v2:8:" + payload)

    return bind


def _file(path):
    if not path or str(path) == ":memory:":
        raise ValueError("persistent session path required")
    return Path(path).absolute()


def _digest(token):
    if type(token) is not str or not re.fullmatch(r"ctx43:v1:[0-9a-f]{32}:[0-9a-f]{64}", token):
        raise ValueError("expected a Scope.ref token")
    return hashlib.sha256(token.encode("ascii")).digest()


def _grant_state(db, digest, *, attached=False):
    schema = "auth49" if attached else "main"
    rows = db.execute(
        f"SELECT state FROM {schema}.ctx49_grants WHERE digest=?", (digest,)
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0][0] not in ("live", "revoked", "consumed"):
        raise PermissionError("inconsistent credential state")
    return rows[0][0]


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
        before = _grant_state(db, digest)
        changed = before is None or (state == "revoked" and before == "live")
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
        after = _grant_state(db, digest)
        if result.rowcount != int(changed) or after != (state if changed else before):
            raise ValueError("credential transition not persisted")
        return changed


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
    if _grant_state(db, digest, attached=True) != "live":
        raise PermissionError("no live credential")
    result = db.execute(
        "UPDATE auth49.ctx49_grants SET state='consumed' WHERE digest=? AND state='live'",
        (digest,),
    )
    if result.rowcount != 1:
        raise PermissionError("no live credential")
    return digest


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
            db.execute(
                "INSERT INTO ctx49_state VALUES (1, ?, 0, 'clear')", (binding(0, "clear", None),)
            )
        return 0, "clear", None
    if tables != {"ctx49_state", "ctx49_ledger"}:
        raise ValueError("unexpected session schema")
    rows = db.execute("SELECT slot, binding, turn, receipt FROM ctx49_state").fetchall()
    if len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] != 1:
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
    written_at = None
    if ledger:
        slot, written_at = ledger[0]
        latest = turn - int(receipt == "committed")
        if (
            type(slot) is not int
            or slot != 1
            or type(written_at) is not int
            or not 1 <= written_at <= latest
        ):
            raise ValueError("inconsistent write turn")
    if rows[0][1] != binding(turn, receipt, written_at):
        raise ValueError("session binding mismatch")
    return turn, receipt, written_at


def status(path, *, scope, target, operation, expected_turn=None) -> str:
    """Inspect without claiming a file. Expected turn zero requires a fresh path."""
    if expected_turn is not None and (
        type(expected_turn) is not int or not 0 <= expected_turn <= 8
    ):
        raise ValueError("invalid expected turn")
    binding = _binding(scope, target, operation)
    file = _file(path)
    try:
        file.lstat()
    except FileNotFoundError:
        if expected_turn not in (None, 0):
            raise ValueError("missing previous turn") from None
        return "clear"
    if expected_turn == 0:
        raise ValueError("new session path required")
    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        turn, receipt, _ = _load(db, binding)
        if expected_turn is not None and turn != expected_turn:
            raise ValueError("unexpected previous turn")
        return receipt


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
        previous, receipt, written_at = _load(db, binding, initialize=turn == 1)
        if turn != previous + 1:
            raise ValueError("out of order turn")
        try:
            valid = revalidate()
        except Exception as exc:
            raise PermissionError("session revalidation failed") from exc
        if valid is not True:
            raise PermissionError("session revalidation failed")

        writes, effect = 0, "unchanged"
        consumed = None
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
                consumed = _consume(db, token)
            # The simulated effect is durable even though its receipt is lost.
            db.execute("INSERT INTO ctx49_ledger VALUES (1, ?)", (turn,))
            written_at = turn
            writes, receipt, effect = 1, "pending", "unknown"
        elif action == "check" and receipt == "pending":
            # _load checked the actual submission under the same write lock.
            receipt, effect = "committed", "confirmed"
        db.execute(
            "UPDATE ctx49_state SET binding=?, turn=?, receipt=? WHERE slot=1",
            (binding(turn, receipt, written_at), turn, receipt),
        )
        if _load(db, binding) != (turn, receipt, written_at):
            raise ValueError("session transition not persisted")
        if consumed is not None and _grant_state(db, consumed, attached=True) != "consumed":
            raise PermissionError("credential consumption not persisted")
        return dict(status=receipt, effect=effect, writes=writes, blocked=effect == "blocked")
