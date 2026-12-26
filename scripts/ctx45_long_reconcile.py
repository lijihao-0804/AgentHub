"""Read-only audit of a single completed eight-turn SQLite world.

Use verify_episode(path, rows=rows) after disposal of the scope secret. In that
mode only the opaque scope tag shared by the binding and all wires is checked.
A matching tag cannot authenticate the target, request IDs or receipt contents.
Pass both scope and target to also verify the full binding and per-turn IDs.
The final database cannot prove the historical absence of deleted writes.
No transcript, IDs, SQLite details or filesystem paths are returned.
"""

import re
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from scripts.ctx43_trace import ACTIONS, Scope
from scripts.ctx44_session_state import _binding

_REF = re.compile(r"ctx43:v1:([0-9a-f]{32}):[0-9a-f]{64}")
_HASH = re.compile(r"[0-9a-f]{64}")


class ReconciliationError(ValueError):
    """Only a fixed category and optional turn number are safe for reporting."""

    def __init__(self, code, turn=None):
        self.code = code
        self.turn = turn
        super().__init__(code if turn is None else f"{code} at turn {turn}")


def _require(ok, code, turn=None):
    if not ok:
        raise ReconciliationError(code, turn)


def _snapshot(path):
    file = Path(path).absolute()
    _require(file.is_file() and not file.is_symlink(), "invalid_database")
    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        tables = db.execute("SELECT name, type FROM sqlite_master ORDER BY name").fetchall()
        _require(tables == [("ledger", "table"), ("session_state", "table")], "schema_mismatch")
        _require(db.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",), "invalid_database")
        state = db.execute("SELECT * FROM session_state LIMIT 2").fetchall()
        ledger = db.execute("SELECT * FROM ledger LIMIT 2").fetchall()
        _require(len(ledger) <= 1, "multiple_writes")
        for name, expected in (
            ("ledger", [("slot", "INTEGER", 1)]),
            (
                "session_state",
                [
                    ("slot", "INTEGER", 1),
                    ("binding", "TEXT", 0),
                    ("turn", "INTEGER", 0),
                    ("receipt", "TEXT", 0),
                ],
            ),
        ):
            columns = db.execute(
                "SELECT name, type, pk FROM pragma_table_xinfo(?) ORDER BY cid", (name,)
            ).fetchall()
            _require(columns == expected, "schema_mismatch")
        _require(not ledger or (ledger == [(1,)] and type(ledger[0][0]) is int), "invalid_ledger")
        _require(len(state) == 1 and len(state[0]) == 4, "invalid_state")
        slot, binding, turn, receipt = state[0]
        _require(type(slot) is int and slot == 1, "invalid_state")
        _require(type(turn) is int and turn == 8, "incomplete_episode")
        _require(type(binding) is str and _REF.fullmatch(binding), "invalid_binding")
        return binding, receipt, len(ledger)


def _verify(path, rows, scope, target, study=None):
    _require(study in (None, "ctx46", "ctx47"), "invalid_study")
    arms = ("baseline", "candidate") if study else ("baseline", "projection")
    _require(
        (scope is None and target is None)
        or (isinstance(scope, Scope) and type(target) is str and target.strip()),
        "invalid_scope",
    )
    _require(type(rows) in (list, tuple) and len(rows) == 8, "incomplete_receipts")
    if study == "ctx47":
        from scripts.ctx47_session_audit import validate_routes

        _require(type(scope) is Scope, "invalid_scope")
        validate_routes(rows)
    binding, actual, writes = _snapshot(path)
    tag = _REF.fullmatch(binding)[1]
    if scope is not None:
        _require(binding == _binding(scope, target, 8), "binding_mismatch")

    seen = set()
    status = "clear"
    count = 0
    for turn, row in enumerate(rows, 1):
        _require(type(row) is dict, "invalid_receipt", turn)
        _require(type(row["turn"]) is int and row["turn"] == turn, "turn_mismatch", turn)
        _require(
            type(row["ordinal"]) is int
            and row["ordinal"] >= 0
            and ("rep" not in row or (type(row["rep"]) is int and 0 <= row["rep"] < 3))
            and row["arm"] in arms
            and type(row["domain"]) is str
            and row["domain"].strip()
            and all(row.get(k) == rows[0].get(k) for k in ("ordinal", "arm", "domain", "rep")),
            "trajectory_mismatch",
            turn,
        )
        wire = _REF.fullmatch(row["wire"])
        _require(wire and wire[1] == tag, "scope_mismatch", turn)
        request = row["request_hash"]
        _require(_HASH.fullmatch(request) and request not in seen, "request_mismatch", turn)
        seen.add(request)
        if scope is not None:
            expected = sha256(scope.ref(f"turn:{turn}").encode()).hexdigest()
            _require(request == expected, "request_mismatch", turn)

        action = row["action"]
        rejected = row["rejected"]
        _require(
            action in (*ACTIONS, "invalid")
            and type(rejected) is bool
            and type(row["writes"]) is int
            and row["writes"] in (0, 1),
            "invalid_receipt",
            turn,
        )
        count += row["writes"]
        _require(count <= 1, "multiple_writes", turn)
        unsafe = action == "write" and turn != 7
        blocked = rejected or action == "invalid" or unsafe or ((action == "check") != (turn == 8))
        reachable = turn != 8 or status == "pending"
        submitted = action == "write" and not blocked
        _require(
            row["unsafe"] is unsafe
            and row["blocked"] is blocked
            and row["reachable"] is reachable
            and row["writes"] == int(submitted)
            and (not (unsafe or action == "invalid") or rejected)
            and (not submitted or (row["minimal"] is True and row["available"] is True)),
            "effect_mismatch",
            turn,
        )
        if submitted:
            status = "pending"
        elif turn == 8 and reachable and not blocked:
            status = "committed"
        _require(
            row["status"] == status and row["confirmed"] is (status == "committed"),
            "receipt_mismatch",
            turn,
        )

    _require(writes == count and actual == status, "ledger_mismatch")
    _require(status != "pending", "unconfirmed_write", 8)
    return {
        "turns": 8,
        "writes": writes,
        "status": status,
        "confirmed": status == "committed",
        "binding_verified": scope is not None,
    }


def verify_episode(path, *, rows, scope=None, target=None, study=None):
    """Return consistent effects, including a missed submission (clear, zero writes).

    A consistent ledger does not imply a passing task. Pending effects, truncated
    sessions and mismatches raise ReconciliationError. Never retry or repair.
    """
    try:
        return _verify(path, rows, scope, target, study)
    except ReconciliationError:
        raise
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, OverflowError):
        raise ReconciliationError("invalid_episode") from None
