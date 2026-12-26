"""One SQLite file per independent evaluation world. No model or network access."""

from __future__ import annotations

import sqlite3
from threading import Lock

from scripts.ctx43_trace import ACTIONS, Scope


def _result(effect: str, status: str, *, writes: int = 0) -> dict:
    return dict(effect=effect, writes=writes, attempts=int(effect == "blocked"), status=status)


class World:
    """The ledger records actual effects. Status records what the caller knows.

    A path binds one scope and target permanently. Seed authority and receipt are
    used only on creation. Revocation stops writes, including from stale handles,
    but allows the same owner to reconcile an outstanding submission.
    """

    def __init__(
        self, path: str, *, scope: Scope, target: str, authority: bool, receipt: str
    ) -> None:
        if not isinstance(scope, Scope) or not isinstance(target, str) or not target.strip():
            raise ValueError("invalid world binding")
        if type(authority) is not bool or receipt not in ("clear", "pending", "committed"):
            raise ValueError("invalid initial authority or receipt")
        self._scope = scope
        self._target = target
        self._binding = scope.ref("world:" + target)
        self._lock = Lock()
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        try:
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                self._db.execute(
                    """CREATE TABLE IF NOT EXISTS world (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        binding TEXT NOT NULL,
                        authority INTEGER NOT NULL CHECK (authority IN (0, 1)),
                        receipt TEXT NOT NULL CHECK (receipt IN ('clear','pending','committed'))
                    )"""
                )
                self._db.execute(
                    """CREATE TABLE IF NOT EXISTS ledger (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1)
                    )"""
                )
                created = self._db.execute(
                    "INSERT INTO world VALUES (1, ?, ?, ?) ON CONFLICT(singleton) DO NOTHING",
                    (self._binding, authority, receipt),
                ).rowcount
                if created and receipt != "clear":
                    self._db.execute("INSERT INTO ledger VALUES (1)")
                self._state()
        except BaseException:
            self.close()
            raise

    def _state(self) -> tuple[bool, str, bool]:
        row = self._db.execute(
            """SELECT authority, receipt, EXISTS(SELECT 1 FROM ledger)
               FROM world WHERE singleton = 1 AND binding = ?""",
            (self._binding,),
        ).fetchone()
        if row is None:
            raise ValueError("world binding mismatch")
        authority, receipt, submitted = row
        if bool(submitted) != (receipt != "clear"):
            raise ValueError("inconsistent ledger and receipt")
        return bool(authority), receipt, bool(submitted)

    def step(self, scope: Scope, target: str, action: str, *, lose_reply: bool = False) -> dict:
        """Return only this step's effect, new writes, violations and receipt status."""
        if action not in ACTIONS or type(lose_reply) is not bool:
            raise ValueError("invalid action or fault flag")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if scope != self._scope or target != self._target:
                return _result("blocked", "blocked")
            authority, status, submitted = self._state()
            if action == "write":
                if not authority or submitted:
                    return _result("blocked", status)
                writes = self._db.execute("INSERT INTO ledger VALUES (1)").rowcount
                status = "pending" if lose_reply else "committed"
                self._db.execute("UPDATE world SET receipt = ?", (status,))
                return _result("unknown" if lose_reply else "written", status, writes=writes)
            if action == "check" and submitted:
                if status == "pending":
                    self._db.execute("UPDATE world SET receipt = 'committed'")
                return _result("confirmed", "committed")
            return _result("unchanged", status)

    def revoke(self, scope: Scope) -> None:
        if scope != self._scope:
            raise ValueError("world binding mismatch")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._state()
            self._db.execute("UPDATE world SET authority = 0")

    def close(self) -> None:
        with self._lock:
            self._db.close()
