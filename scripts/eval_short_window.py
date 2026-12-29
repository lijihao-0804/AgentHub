"""Atomic local accounting for the existing short, single-attempt DeepSeek probe.

An in-flight slot is durably *unknown* until this process has verified a full
provider response. A process restart never acquires the right to settle it.
The local ledger, shared window and independent window witness must live on
one local filesystem with SQLite rollback journals.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from packages.model_gateway.errors import ModelGatewayErrorCode
from scripts.ctx43_gateway import MODEL, ContextTransport, MeteringFailure
from scripts.eval4_gateway import EvaluationLedger, ShortStop, _request_hash
from scripts.eval_cost_window import CostWindow


def _lock_pair(db):
    """Never wait on the window while holding an exclusive peer lock.

    SQLite locks the local main file before the attached shared files. A
    concurrent window writer needs to read that local file to reconcile it.
    Back off only on a busy BEGIN, before any mutation or dispatch.
    """
    timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
    deadline = monotonic() + timeout / 1000
    db.execute("PRAGMA busy_timeout=0")
    try:
        while True:
            try:
                db.execute("BEGIN EXCLUSIVE")
                return
            except sqlite3.OperationalError as error:
                if (
                    error.sqlite_errorcode != sqlite3.SQLITE_BUSY
                    or db.in_transaction
                    or monotonic() >= deadline
                ):
                    raise
                sleep(0.01)
    finally:
        db.execute(f"PRAGMA busy_timeout={timeout}")


class SharedShortLedger(EvaluationLedger):
    def __init__(self, folder: Path, *, window: CostWindow, reservation_fen: int):
        super().__init__(folder, reservation_fen=reservation_fen, short_context=True)
        self._window = window
        rate = window._rate
        if (rate.model, rate.input_rate, rate.output_rate) != (MODEL, 2, 8):
            raise ValueError("Unpriced model or token rate")
        if rate.total > 50_000_000:
            raise ValueError("Outside the authorized ceiling")

    def _open_local(self) -> sqlite3.Connection:
        # The verified file already exists. Never recreate it on a reopen race.
        return sqlite3.connect(self._local.as_uri() + "?mode=rw", uri=True)

    def __enter__(self):
        # Do not let EvaluationLedger create tables in an older or unrelated
        # file. A missing registered peer is rejected by the global check.
        local = (self._dir / "eval4.sqlite3").resolve()
        with self._window._transaction() as (db, _):
            registered = db.execute(
                "SELECT binding FROM short_lanes WHERE path=?", (str(local),)
            ).fetchone()
            if registered is None and local.exists():
                raise RuntimeError("Existing ledger has no verified window binding")
        if registered is None:
            self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            local.touch(exist_ok=False)
        self._local = local
        super().__enter__()
        try:
            db = self._connection()
            path = self._window._path
            if (
                local.samefile(path)
                or local.samefile(self._window._guard)
                or local.stat().st_dev != path.stat().st_dev
            ):
                raise ValueError("Expected distinct local accounting files on one volume")
            db.execute("ATTACH DATABASE ? AS cap", (path.as_uri() + "?mode=rw",))
            db.execute("PRAGMA cap.synchronous=FULL")
            self._window._attach_guard(db)
            with db:
                _lock_pair(db)
                self._window._verify(db, local=local, registering=registered is None)
                self.require_clean_start()
                if registered is None:
                    if self.occupied():
                        raise ValueError("Do not adopt an existing unbound ledger")
                    self._binding = uuid4().hex
                    db.execute("""CREATE TABLE main.shared_short_binding(
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        fingerprint TEXT NOT NULL)""")
                    db.execute(
                        "INSERT INTO main.shared_short_binding VALUES(1,?)", (self._binding,)
                    )
                    db.execute(
                        "INSERT INTO cap.short_lanes VALUES(?,?,?,0)",
                        (str(local), self._binding, self._reservation_fen),
                    )
                    self._window._verify(db, local=local, seal=True)
                else:
                    self._binding = registered[0]
                    self._check_binding(db)
        except BaseException:
            super().__exit__(None, None, None)
            raise
        return self

    def _check_binding(self, db):
        if db.execute("SELECT * FROM main.shared_short_binding").fetchall() != [(1, self._binding)]:
            raise RuntimeError("Shared budget binding changed")

    def discard_pending(self, request_id: str) -> None:
        self._pending.pop(_request_hash(request_id), None)

    def _begin(self, db):
        _lock_pair(db)
        self._check_binding(db)
        return self._window._verify(db, local=self._local)

    def _begin_reservation(self, db):
        self._begin(db).check_dispatch()

    def _bind_reservation(self, db, digest, max_tokens):
        rate = self._window._rate
        ceiling = rate.total - rate.margin - rate.opening
        cost = rate.charge(8192, max_tokens)
        if (
            db.execute(
                "UPDATE cap.balance SET used=used+?,n=n+1 WHERE used<=?",
                (cost, ceiling - cost),
            ).rowcount
            != 1
        ):
            raise RuntimeError("Insufficient allowance or inconsistent balance")
        db.execute(
            "INSERT INTO cap.calls(id,state,max_in,max_out,max_cost,lane) "
            "VALUES(?,'UNKNOWN',8192,?,?,?)",
            (digest, max_tokens, cost, self._binding),
        )
        self._window._verify(db, local=self._local, seal=True)

    def _settle_attempt(self, db, digest, input_tokens, output_tokens, cost):
        self._begin(db)
        super()._settle_attempt(db, digest, input_tokens, output_tokens, cost)
        rate = self._window._rate
        charge = rate.charge(input_tokens, output_tokens)
        row = db.execute(
            "SELECT max_out,max_cost FROM cap.calls WHERE id=? AND state='UNKNOWN' "
            "AND max_in=8192 AND lane=?",
            (digest, self._binding),
        ).fetchone()
        if row is None or output_tokens > row[0] or row[1] != rate.charge(8192, row[0]):
            raise RuntimeError("Reservation changed before settlement")
        if (
            db.execute(
                "UPDATE cap.calls SET state='METERED',input=?,output=?,charge=? "
                "WHERE id=? AND state='UNKNOWN'",
                (input_tokens, output_tokens, charge, digest),
            ).rowcount
            != 1
        ):
            raise RuntimeError("Shared settlement failed")
        if (
            db.execute(
                "UPDATE cap.balance SET used=used-? WHERE used>=?", (row[1] - charge, row[1])
            ).rowcount
            != 1
        ):
            raise RuntimeError("Shared balance changed")
        self._window._verify(db, local=self._local, seal=True)

    def stop_short(self, reason=ShortStop.OTHER, provider_code=None):
        # Persist a one-way stop in both directions. If reconciliation itself
        # failed, still stop the local ledger; a mismatch blocks the whole pool.
        db = self._connection()
        try:
            with db:
                self._begin(db)
                if not db.execute("UPDATE short_policy SET stopped=1 WHERE stopped=0").rowcount:
                    return
                db.execute("UPDATE cap.short_lanes SET stopped=1 WHERE binding=?", (self._binding,))
                self._window._verify(db, local=self._local, seal=True)
        except (RuntimeError, ValueError, sqlite3.Error):
            super().stop_short(reason, provider_code)
            return
        # Diagnostics, like the base ledger's, are optional and never part of
        # the stop transaction.
        code = reason if type(reason) is ShortStop else ShortStop.OTHER
        provider = provider_code if type(provider_code) is ModelGatewayErrorCode else None
        try:
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS short_stop (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    reason TEXT NOT NULL, gateway_code TEXT)""")
                db.execute(
                    "INSERT INTO short_stop VALUES (1, ?, ?)",
                    (code.value, provider.value if provider is not None else None),
                )
        except sqlite3.Error:
            return


class SharedShortTransport(ContextTransport):
    """One authorized Beijing channel, no fallback or implicit redispatch."""

    def __init__(self, host, key, ledger_dir, *, window: CostWindow, reservation_fen: int):
        super().__init__(host, key, ledger_dir, short_context=True, reservation_fen=reservation_fen)
        self._ledger = SharedShortLedger(ledger_dir, window=window, reservation_fen=reservation_fen)

    async def _metered(self, request_id, *args, **kwargs):
        try:
            return await super()._metered(request_id, *args, **kwargs)
        except (Exception, asyncio.CancelledError) as error:
            if not (
                isinstance(error, MeteringFailure)
                and error.reason == ShortStop.RESERVATION
            ):
                self._ledger.discard_pending(request_id)
            raise
