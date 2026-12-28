"""Atomic local accounting for the existing short, single-attempt DeepSeek probe.

An in-flight slot is durably *unknown* until this process has verified a full
provider response. A process restart never acquires the right to settle it.
Both databases must live on a local filesystem with SQLite rollback journals.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import astuple
from pathlib import Path

from scripts.ctx43_gateway import MODEL, ContextTransport
from scripts.eval4_gateway import EvaluationLedger
from scripts.eval_cost_window import UNKNOWN_STOP, CostWindow


class SharedShortLedger(EvaluationLedger):
    def __init__(self, folder: Path, *, window: CostWindow, reservation_fen: int):
        super().__init__(folder, reservation_fen=reservation_fen, short_context=True)
        self._window = window
        rate = window._rate
        if (rate.model, rate.input_rate, rate.output_rate) != (MODEL, 2, 8):
            raise ValueError("Unpriced model or token rate")
        if rate.total > 50_000_000:
            raise ValueError("Outside the authorized ceiling")

    def __enter__(self):
        self._window.audit()
        super().__enter__()
        try:
            db = self._connection()
            path = self._window._path
            local = (self._dir / "eval4.sqlite3").resolve()
            if local.samefile(path) or local.stat().st_dev != path.stat().st_dev:
                raise ValueError("Expected distinct local accounting files on one volume")
            db.execute("ATTACH DATABASE ? AS cap", (path.as_uri() + "?mode=rw",))
            db.execute("PRAGMA cap.synchronous=FULL")
            self._check_pair(db)
            self.require_clean_start()
            with db:
                db.execute("BEGIN EXCLUSIVE")
                db.execute("""CREATE TABLE IF NOT EXISTS main.shared_short_binding(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), fingerprint TEXT NOT NULL)""")
                if not db.execute("SELECT 1 FROM main.shared_short_binding").fetchone():
                    if self.occupied():
                        raise ValueError("Do not adopt an existing unbound ledger")
                    db.execute(
                        "INSERT INTO main.shared_short_binding VALUES(1,?)", (self._binding(),)
                    )
                self._check_binding(db)
            # Do not adopt an unrelated ledger or a partial historical bundle.
            if db.execute("""
                SELECT 1 FROM main.attempts a LEFT JOIN cap.calls c ON c.id=a.request_hash
                WHERE c.id IS NULL OR c.state!='METERED' OR a.input_tokens IS NOT c.input
                OR a.output_tokens IS NOT c.output OR a.reserved_fen!=2 OR c.max_in!=8192
                OR a.cost_cny IS NOT printf('0.%06d',c.charge) LIMIT 1
            """).fetchone():
                raise RuntimeError("Unmatched local accounting record")
        except BaseException:
            super().__exit__(None, None, None)
            raise
        return self

    def _binding(self):
        raw = json.dumps(
            (str(self._window._path), astuple(self._window._rate)), separators=(",", ":")
        )
        return hashlib.sha256(raw.encode()).hexdigest()

    def _check_binding(self, db):
        if db.execute("SELECT * FROM main.shared_short_binding").fetchall() != [
            (1, self._binding())
        ]:
            raise RuntimeError("Shared budget binding changed")

    def _check_pair(self, db):
        for name in ("main", "cap"):
            if (
                db.execute(f"PRAGMA {name}.journal_mode").fetchone()[0]
                not in {"delete", "truncate", "persist"}
                or db.execute(f"PRAGMA {name}.synchronous").fetchone()[0] < 2
            ):
                raise RuntimeError("Atomic accounting requires synchronous rollback journals")
        if db.execute("SELECT * FROM cap.policy").fetchall() != [astuple(self._window._rate)]:
            raise RuntimeError("Cost policy changed")

    def _begin_reservation(self, db):
        # Lock both rollback journals up front, avoiding a read-to-write
        # upgrade race on the attached budget. The transaction ends before IO.
        db.execute("BEGIN EXCLUSIVE")

    def _bind_reservation(self, db, digest, max_tokens):
        self._check_pair(db)
        self._check_binding(db)
        rate = self._window._rate
        ceiling = rate.total - rate.margin - rate.opening
        cost = rate.charge(8192, max_tokens)
        used, slots, open_count = db.execute("""
            SELECT coalesce(sum(coalesce(charge,max_cost)),0),count(*),
              coalesce(sum(state!='METERED'),0) FROM cap.calls
        """).fetchone()
        if open_count >= UNKNOWN_STOP:
            raise RuntimeError("Unresolved provider attempts block dispatch")
        if (
            db.execute(
                "UPDATE cap.balance SET used=used+?,n=n+1 WHERE used=? AND n=? AND used<=?",
                (cost, used, slots, ceiling - cost),
            ).rowcount
            != 1
        ):
            raise RuntimeError("Insufficient allowance or inconsistent balance")
        db.execute(
            "INSERT INTO cap.calls(id,state,max_in,max_out,max_cost) VALUES(?,'UNKNOWN',8192,?,?)",
            (digest, max_tokens, cost),
        )

    def _settle_attempt(self, db, digest, input_tokens, output_tokens, cost):
        db.execute("BEGIN EXCLUSIVE")
        super()._settle_attempt(db, digest, input_tokens, output_tokens, cost)
        self._check_pair(db)
        self._check_binding(db)
        rate = self._window._rate
        charge = rate.charge(input_tokens, output_tokens)
        row = db.execute(
            "SELECT max_out,max_cost FROM cap.calls WHERE id=? AND state='UNKNOWN' AND max_in=8192",
            (digest,),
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


class SharedShortTransport(ContextTransport):
    """One authorized Beijing channel, no fallback or implicit redispatch."""

    def __init__(self, host, key, ledger_dir, *, window: CostWindow, reservation_fen: int):
        super().__init__(host, key, ledger_dir, short_context=True, reservation_fen=reservation_fen)
        self._ledger = SharedShortLedger(ledger_dir, window=window, reservation_fen=reservation_fen)
