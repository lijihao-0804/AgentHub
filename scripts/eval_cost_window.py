"""Shared, fail-closed spending control for concurrent model experiments.

An outer limit, independent of formal slots and their immutable local ledgers.
Integer micro-CNY, pessimistic input and output prices, no cache or batch credits.
A call with incomplete metering never frees a slot or any of its reservation.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass
from pathlib import Path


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
        self._rate = tariff

    def initialize(self):
        # Never silently overwrite a previous run, even with an identical policy.
        self._path.touch(exist_ok=False)
        with closing(sqlite3.connect(self._path)) as db, db:
            db.executescript("""
              BEGIN IMMEDIATE;
              CREATE TABLE policy(model TEXT NOT NULL,ir INTEGER NOT NULL,orr INTEGER NOT NULL,
                total INTEGER NOT NULL,margin INTEGER NOT NULL,opening INTEGER NOT NULL,
                evidence TEXT NOT NULL);
              CREATE TABLE calls(
                id TEXT PRIMARY KEY NOT NULL, state TEXT NOT NULL
                CHECK(state IN ('ACTIVE','UNKNOWN','METERED')),
                max_in INTEGER NOT NULL CHECK(max_in>0),max_out INTEGER NOT NULL CHECK(max_out>0),
                max_cost INTEGER NOT NULL CHECK(max_cost>0),
                input INTEGER, output INTEGER, charge INTEGER,
                CHECK((state='METERED' AND input IS NOT NULL AND output IS NOT NULL
                  AND charge IS NOT NULL AND input BETWEEN 1 AND max_in
                  AND output BETWEEN 1 AND max_out AND charge BETWEEN 1 AND max_cost)
                OR (state!='METERED' AND input IS NULL AND output IS NULL AND charge IS NULL)));
              CREATE TABLE balance(used INTEGER NOT NULL CHECK(used>=0),
                n INTEGER NOT NULL CHECK(n>=0));
              INSERT INTO balance VALUES(0,0);
            """)
            db.execute("INSERT INTO policy VALUES(?,?,?,?,?,?,?)", astuple(self._rate))

    @contextmanager
    def _transaction(self):
        with (
            closing(sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db,
            db,
        ):
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT * FROM policy").fetchall() != [astuple(self._rate)]:
                raise RuntimeError("Cost policy changed")
            yield db

    def reserve(self, slot: str, *, model: str, input_limit: int, output_limit: int):
        if model != self._rate.model:
            raise ValueError("Unpriced deployment")
        bound = self._rate.charge(input_limit, output_limit)
        cap = self._rate.total - self._rate.opening - self._rate.margin
        if bound > cap:
            raise RuntimeError("Insufficient evaluation allowance")
        with self._transaction() as db:
            if (
                db.execute("SELECT count(*) FROM calls WHERE state='UNKNOWN'").fetchone()[0]
                >= UNKNOWN_STOP
            ):
                raise RuntimeError("Unresolved provider attempts block dispatch")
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
        with self._transaction() as db:
            row = db.execute(
                "SELECT max_in,max_out,max_cost FROM calls WHERE id=? AND state='ACTIVE'", (key,)
            ).fetchone()
            if (
                row is None
                or input_tokens > row[0]
                or output_tokens > row[1]
                or self._rate.charge(*row[:2]) != row[2]
            ):
                raise ValueError("Missing, changed, or already closed reservation")
            db.execute(
                "UPDATE calls SET state='METERED',input=?,output=?,charge=? WHERE id=?",
                (input_tokens, output_tokens, charge, key),
            )
            if (
                db.execute(
                    "UPDATE balance SET used=used-? WHERE used>=?", (row[2] - charge, row[2])
                ).rowcount
                != 1
            ):
                raise RuntimeError("Reservation totals changed")
        return charge

    def mark_unknown(self, slot: str):
        with self._transaction() as db:
            if (
                db.execute(
                    "UPDATE calls SET state='UNKNOWN' WHERE id=? AND state='ACTIVE'",
                    (_digest(slot),),
                ).rowcount
                != 1
            ):
                raise ValueError("Not an active reservation")

    def audit(self) -> Balance:
        with self._transaction() as db:
            rows = db.execute(
                """SELECT state,count(*),sum(coalesce(charge,max_cost)),
                   sum(max_cost!=max_in*?+max_out*? OR
                     (state='METERED' AND charge!=input*?+output*?))
                   FROM calls GROUP BY state""",
                (self._rate.input_rate, self._rate.output_rate) * 2,
            ).fetchall()
            amounts = {key: cost for key, _, cost, _ in rows}
            counts = {key: n for key, n, _, _ in rows}
            used = sum(amounts.values())
            available = self._rate.total - self._rate.margin - self._rate.opening - used
            if (
                available < 0
                or any(r[3] for r in rows)
                or db.execute("SELECT * FROM balance").fetchall() != [(used, sum(counts.values()))]
            ):
                raise RuntimeError("Evaluation balance mismatch")
        states = ("METERED", "ACTIVE", "UNKNOWN")
        return Balance(
            self._rate.opening,
            *(amounts.get(k, 0) for k in states),
            available,
            *(counts.get(k, 0) for k in states),
        )
