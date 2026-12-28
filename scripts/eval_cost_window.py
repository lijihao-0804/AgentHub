"""Shared, fail-closed spending control for concurrent model experiments.

An outer limit, independent of formal slots and their immutable local ledgers.
Integer micro-CNY, pessimistic input and output prices, no cache or batch credits.
A call with incomplete metering never frees a slot or any of its reservation.

Each new window has an adjacent .guard.sqlite3 committed in the same SQLite
rollback-journal transaction. It witnesses the window even before the first
short ledger is registered. Never bootstrap a missing witness on reopen. Keep
all files together; detecting a rollback of the *entire* bundle additionally
requires a trusted latest backup/checkpoint outside this process.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass
from pathlib import Path
from uuid import uuid4


def _whole(value: int, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= 10**12


@dataclass(frozen=True)
class Tariff:
    model: str
    input_rate: int
    output_rate: int
    total: int
    margin: int
    opening: int
    evidence: str

    def __post_init__(self):
        if (
            not isinstance(self.model, str)
            or not self.model.strip()
            or not all(_whole(x, 1) for x in (self.input_rate, self.output_rate, self.total))
            or not all(_whole(x) for x in (self.opening, self.margin))
            or self.margin + self.opening > self.total
            or not isinstance(self.evidence, str)
            or not re.fullmatch("[0-9a-f]{64}", self.evidence)
        ):
            raise ValueError("Invalid evaluation tariff")

    def charge(self, input_tokens: int, output_tokens: int) -> int:
        if not _whole(input_tokens, 1) or not _whole(output_tokens, 1):
            raise ValueError("Missing or invalid usage")
        return input_tokens * self.input_rate + output_tokens * self.output_rate


@dataclass(frozen=True)
class Balance:
    opening: int
    metered: int
    pending: int
    unknown: int
    available: int
    completed_calls: int
    pending_calls: int
    unknown_calls: int

    def check_dispatch(self):
        if self.pending_calls + self.unknown_calls >= UNKNOWN_STOP:
            raise RuntimeError("Unresolved provider attempts block dispatch")


def _digest(slot: str) -> str:
    if not isinstance(slot, str) or not slot.strip():
        raise ValueError("Missing physical request identity")
    return hashlib.sha256(slot.encode()).hexdigest()


# Never accept a new dispatch behind the third unresolved provider attempt.
# Enforce this under the writer lock, not just in a caller's preflight.
UNKNOWN_STOP = 3


class CostWindow:
    """Explicit bootstrap once. Reopening never creates a new empty balance."""

    def __init__(self, path: Path, tariff: Tariff):
        self._path = path.resolve()
        self._guard = self._path.with_name(self._path.name + ".guard.sqlite3")
        self._rate = tariff

    def _attach_guard(self, db):
        if (
            not self._guard.is_file()
            or self._guard.is_symlink()
            or self._guard.samefile(self._path)
            or self._guard.stat().st_dev != self._path.stat().st_dev
        ):
            raise RuntimeError("Missing or invalid window witness; do not adopt legacy ledgers")
        db.execute("ATTACH DATABASE ? AS witness", (self._guard.as_uri() + "?mode=rw",))
        db.execute("PRAGMA witness.synchronous=FULL")

    def initialize(self):
        # Never silently overwrite a previous run, even with an identical policy.
        if self._guard.exists():
            raise FileExistsError("Window witness already exists")
        self._path.touch(exist_ok=False)
        self._guard.touch(exist_ok=False)
        with closing(sqlite3.connect(self._path.as_uri(), uri=True)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            self._attach_guard(db)
            db.executescript("""
              BEGIN IMMEDIATE;
              CREATE TABLE witness.seal(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                checksum TEXT NOT NULL);
              INSERT INTO witness.seal VALUES(1,'');
              CREATE TABLE policy(model TEXT NOT NULL,ir INTEGER NOT NULL,orr INTEGER NOT NULL,
                total INTEGER NOT NULL,margin INTEGER NOT NULL,opening INTEGER NOT NULL,
                evidence TEXT NOT NULL,window_id TEXT NOT NULL);
              CREATE TABLE short_lanes(
                path TEXT PRIMARY KEY NOT NULL, binding TEXT NOT NULL UNIQUE,
                ceiling INTEGER NOT NULL, stopped INTEGER NOT NULL CHECK(stopped IN (0,1)));
              CREATE TABLE calls(
                id TEXT PRIMARY KEY NOT NULL, state TEXT NOT NULL
                CHECK(state IN ('ACTIVE','UNKNOWN','METERED')),
                max_in INTEGER NOT NULL CHECK(max_in>0),max_out INTEGER NOT NULL CHECK(max_out>0),
                max_cost INTEGER NOT NULL CHECK(max_cost>0),
                input INTEGER, output INTEGER, charge INTEGER, lane TEXT,
                CHECK((state='METERED' AND input IS NOT NULL AND output IS NOT NULL
                  AND charge IS NOT NULL AND input BETWEEN 1 AND max_in
                  AND output BETWEEN 1 AND max_out AND charge BETWEEN 1 AND max_cost)
                OR (state!='METERED' AND input IS NULL AND output IS NULL AND charge IS NULL)));
              CREATE TABLE balance(used INTEGER NOT NULL CHECK(used>=0),
                n INTEGER NOT NULL CHECK(n>=0));
              INSERT INTO balance VALUES(0,0);
            """)
            # The extra identity also fences older binaries comparing SELECT *.
            db.execute(
                "INSERT INTO policy VALUES(?,?,?,?,?,?,?,?)", (*astuple(self._rate), uuid4().hex)
            )
            self._verify(db, seal=True)

    @staticmethod
    def _check_journal(db, schema):
        if (
            db.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0]
            not in {"delete", "truncate", "persist"}
            or db.execute(f"PRAGMA {schema}.synchronous").fetchone()[0] < 2
        ):
            raise RuntimeError("Atomic accounting requires synchronous rollback journals")

    @staticmethod
    def _check_lane(db, binding, ceiling, stopped, expected):
        if (
            db.execute("SELECT * FROM main.shared_short_binding").fetchall() != [(1, binding)]
            or db.execute("SELECT * FROM main.short_policy").fetchall() != [(1, ceiling, stopped)]
            or len(expected) * 2 > ceiling
            or db.execute("""
                SELECT request_hash,reserved_fen,status,input_tokens,output_tokens,cost_cny
                FROM main.attempts ORDER BY request_hash
            """).fetchall()
            != expected
        ):
            raise RuntimeError("Short ledger binding or attempts mismatch")

    def _verify(
        self,
        db: sqlite3.Connection,
        *,
        local: Path | None = None,
        seal: bool = False,
        registering: bool = False,
    ) -> Balance:
        """Called under the shared writer lock, before and after each mutation.

        Verify the witness before following any persisted lane path. Compare
        exact sorted attempt records in both directions, including open slots.
        Only the current lane is attached; peers are read one at a time so the
        SQLite attachment limit does not bound the number of participants.
        """
        cap = "main" if local is None else "cap"
        self._check_journal(db, "main")
        self._check_journal(db, "witness")
        if local is not None:
            self._check_journal(db, "cap")
        policy = db.execute(f"SELECT * FROM {cap}.policy").fetchall()
        if len(policy) != 1 or policy[0][:-1] != astuple(self._rate):
            raise RuntimeError("Cost policy changed")
        lanes = db.execute(f"SELECT * FROM {cap}.short_lanes ORDER BY path").fetchall()
        calls = db.execute(f"SELECT * FROM {cap}.calls ORDER BY id").fetchall()
        counter = db.execute(f"SELECT * FROM {cap}.balance").fetchall()
        payload = json.dumps(
            (str(self._path), policy, lanes, calls, counter), separators=(",", ":")
        )
        checksum = hashlib.sha256(payload.encode()).hexdigest()
        if not seal and db.execute("SELECT * FROM witness.seal").fetchall() != [(1, checksum)]:
            raise RuntimeError("Window witness mismatch; reconcile before use")

        balance, attempts = self._reconcile_calls(calls, counter)
        self._reconcile_lanes(db, local, lanes, attempts, registering)
        if seal:
            changed = db.execute(
                "UPDATE witness.seal SET checksum=? WHERE singleton=1", (checksum,)
            ).rowcount
            if changed != 1 or db.execute("SELECT * FROM witness.seal").fetchall() != [
                (1, checksum)
            ]:
                raise RuntimeError("Could not commit window witness")
        return balance

    def _reconcile_calls(self, calls, counter):
        counts = dict.fromkeys(("METERED", "ACTIVE", "UNKNOWN"), 0)
        amounts = counts.copy()
        attempts = defaultdict(list)
        for key, state, max_in, max_out, bound, inputs, outputs, charge, binding in calls:
            done = state == "METERED"
            if (
                state not in counts
                or bound != self._rate.charge(max_in, max_out)
                or (
                    done
                    and (
                        charge != self._rate.charge(inputs, outputs)
                        or inputs > max_in
                        or outputs > max_out
                    )
                )
                or (not done and (inputs, outputs, charge) != (None, None, None))
            ):
                raise RuntimeError("Invalid evaluation charge or limits")
            counts[state] += 1
            amounts[state] += charge if done else bound
            if binding is not None:
                if state == "ACTIVE" or max_in != 8192 or max_out > 160:
                    raise RuntimeError("Invalid short reservation")
                status = "SETTLED_ESTIMATE" if done else "RESERVED_OR_UNKNOWN"
                cost = f"0.{charge:06d}" if done else None
                attempts[binding].append((key, 2, status, inputs, outputs, cost))
        used = sum(amounts.values())
        available = self._rate.total - self._rate.margin - self._rate.opening - used
        if available < 0 or counter != [(used, len(calls))]:
            raise RuntimeError("Evaluation balance mismatch")
        return Balance(self._rate.opening, *amounts.values(), available, *counts.values()), attempts

    def _reconcile_lanes(self, db, local, lanes, attempts, registering):
        found = local is None
        for path, binding, ceiling, stopped in lanes:
            expected = attempts.pop(binding, [])
            file = Path(path)
            if not file.is_file() or file.resolve() != file:
                raise RuntimeError("Missing or moved short ledger")
            if local is not None and path == str(local):
                self._check_lane(db, binding, ceiling, stopped, expected)
                found = True
            else:
                with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as peer:
                    peer.execute("BEGIN")
                    self._check_journal(peer, "main")
                    self._check_lane(peer, binding, ceiling, stopped, expected)
        if attempts or (not found and not registering):
            raise RuntimeError("Unmatched short ledger binding")

    @contextmanager
    def _transaction(self, *, write=False):
        with (
            closing(sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db,
            db,
        ):
            db.execute("PRAGMA synchronous=FULL")
            self._attach_guard(db)
            db.execute("BEGIN IMMEDIATE")
            yield db, self._verify(db)
            if write:
                self._verify(db, seal=True)

    def reserve(self, slot: str, *, model: str, input_limit: int, output_limit: int):
        if model != self._rate.model:
            raise ValueError("Unpriced deployment")
        bound = self._rate.charge(input_limit, output_limit)
        cap = self._rate.total - self._rate.opening - self._rate.margin
        if bound > cap:
            raise RuntimeError("Insufficient evaluation allowance")
        with self._transaction(write=True) as (db, balance):
            balance.check_dispatch()
            if (
                db.execute(
                    "UPDATE balance SET used=used+?,n=n+1 WHERE used<=?", (bound, cap - bound)
                ).rowcount
                != 1
            ):
                raise RuntimeError("Insufficient evaluation allowance")
            db.execute(
                "INSERT INTO calls(id,state,max_in,max_out,max_cost) VALUES(?,'ACTIVE',?,?,?)",
                (_digest(slot), input_limit, output_limit, bound),
            )

    def settle(self, slot: str, *, input_tokens: int, output_tokens: int) -> int:
        """Settle exactly once, after checking the provider's terminal usage."""
        charge = self._rate.charge(input_tokens, output_tokens)
        key = _digest(slot)
        with self._transaction(write=True) as (db, _):
            row = db.execute(
                "SELECT max_in,max_out,max_cost FROM calls "
                "WHERE id=? AND state='ACTIVE' AND lane IS NULL",
                (key,),
            ).fetchone()
            if (
                row is None
                or input_tokens > row[0]
                or output_tokens > row[1]
                or self._rate.charge(*row[:2]) != row[2]
            ):
                raise ValueError("Missing, changed, or already closed reservation")
            changed = db.execute(
                "UPDATE calls SET state='METERED',input=?,output=?,charge=? "
                "WHERE id=? AND state='ACTIVE' AND lane IS NULL",
                (input_tokens, output_tokens, charge, key),
            ).rowcount
            if changed != 1:
                raise RuntimeError("Settlement state did not advance")
            if (
                db.execute(
                    "UPDATE balance SET used=used-? WHERE used>=?", (row[2] - charge, row[2])
                ).rowcount
                != 1
            ):
                raise RuntimeError("Reservation totals changed")
        return charge

    def mark_unknown(self, slot: str):
        with self._transaction(write=True) as (db, _):
            if (
                db.execute(
                    "UPDATE calls SET state='UNKNOWN' WHERE id=? AND state='ACTIVE'",
                    (_digest(slot),),
                ).rowcount
                != 1
            ):
                raise ValueError("Not an active reservation")

    def audit(self) -> Balance:
        with self._transaction() as (_, balance):
            return balance
