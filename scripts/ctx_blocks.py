"""Opt-in checkpoints for a *new* frozen short-context trial.

One durable ledger, non-transferable block ceilings. No raw sample, answer or
provider identifier is stored. Opening a ledger never adopts an in-flight call.
The existing native holdout binding must still be acquired before materialization.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import secrets
import sqlite3
from contextlib import contextmanager

from scripts.ctx48_recovery import analyze
from scripts.eval4_gateway import EvaluationLedger, _request_hash


def _require(condition):
    if not condition:
        raise ValueError("Frozen block accounting mismatch")


def _hash(value):
    return hashlib.sha256(
        json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


def _digest(s):
    _require(type(s) is str and re.fullmatch("[0-9a-f]{64}", s))
    return s


def _permit(check):
    allowed = check() if callable(check) else False
    if inspect.iscoroutine(allowed):
        allowed.close()
    if allowed is not True:
        raise PermissionError("Trial no longer authorized")


class BlockLedger(EvaluationLedger):
    """Short-call ledger. A slot can only move forward, never be recycled.

    The manifest is an externally trusted binding of the experiment, workspace,
    dataset, method, build, authorization scope, tariff and limits. The request
    tuple must contain the original route-specific logical keys, in frozen order.
    """

    def __init__(self, ledger_dir, *, manifest, requests, block_size, registered=False):
        _require(type(requests) is tuple and 1 <= len(requests) <= 2500)
        _require(type(block_size) is int and 0 < block_size <= 2500)
        keys = tuple(map(_request_hash, requests))
        _require(len(set(keys)) == len(keys))
        self._keys = keys
        self._ids = dict(zip(keys, requests, strict=True))
        self._order = {k: i for i, k in enumerate(keys)}
        self._width = block_size
        _require(type(registered) is bool)
        self._registered = registered
        self._audit_only = False
        self._active_block = None
        self._binding = _hash(["ctx-blocks-v1", _digest(manifest), block_size, keys, registered])
        self._started_here = set()
        self._prior = set()
        super().__init__(ledger_dir, reservation_fen=2 * len(keys), short_context=True)

    @property
    def binding(self):
        return self._binding

    @property
    def directory(self):
        return self._dir

    def read_attempt(self, request_hash):
        _require(_digest(request_hash) in self._ids)
        db = self._connection()
        with db:
            db.execute("BEGIN")
            self._pinned(db, writable=False)
            row = db.execute(
                "SELECT status,input_tokens,output_tokens FROM attempts WHERE request_hash=?",
                (request_hash,),
            ).fetchone()
        if row is None:
            return None
        return dict(
            request_hash=request_hash, status=row[0], input_tokens=row[1], output_tokens=row[2]
        )

    @contextmanager
    def reconcile_stopped(self):
        """Open an explicitly stopped ledger for score recovery, sealing and appendices.

        No schema changes, no re-enablement and no pending call ownership transfer.
        Use ctx_reconcile on a detached snapshot when only statistics are needed.
        """
        _require(self._db is None)
        path = (self.directory / "eval4.sqlite3").resolve(strict=True)
        self._db = db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
        self._audit_only = True
        try:
            with db:
                db.execute("BEGIN")
                _require(
                    db.execute("SELECT ceiling, stopped FROM short_policy").fetchall()
                    == [(self._reservation_fen, 1)]
                )
                self._inspect(db)
            yield self
        finally:
            self.__exit__(None, None, None)
            self._audit_only = False

    def _check_policy(self, db):
        _require(not self._audit_only)
        return super()._check_policy(db)

    def __enter__(self):
        super().__enter__()
        try:
            db = self._connection()
            with db:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute(
                    "SELECT name FROM sqlite_master WHERE name LIKE 'ctx_%'"
                ).fetchall()
                if not existing:
                    _require(self.occupied() == 0)
                    for sql in (
                        "CREATE TABLE ctx_manifest(binding TEXT PRIMARY KEY,seal TEXT,nonce TEXT)",
                        "CREATE TABLE ctx_opened(block INTEGER PRIMARY KEY)",
                        "CREATE TABLE ctx_sent(request_hash TEXT PRIMARY KEY)",
                        "CREATE TABLE ctx_returned(request_hash TEXT PRIMARY KEY, "
                        "incoming INTEGER NOT NULL,outgoing INTEGER NOT NULL, "
                        "ceiling INTEGER NOT NULL,digest TEXT NOT NULL)",
                        "CREATE TABLE ctx_grade(request_hash TEXT PRIMARY KEY, "
                        "passed INTEGER, limited INTEGER)",
                        """CREATE TRIGGER guard_sealed_settlement BEFORE UPDATE ON attempts
                            WHEN EXISTS(SELECT 1 FROM ctx_manifest WHERE seal IS NOT NULL)
                            BEGIN SELECT RAISE(ABORT,'Frozen settlement'); END""",
                        "CREATE TABLE ctx_late(request_hash TEXT, digest TEXT, "
                        "PRIMARY KEY(request_hash,digest))",
                    ):
                        db.execute(sql)
                    db.execute(
                        "INSERT INTO ctx_manifest VALUES (?,NULL,?)",
                        (self._binding, secrets.token_hex(32)),
                    )
                self._inspect(db)
                self._prior = {
                    r[0]
                    for r in db.execute(
                        "SELECT request_hash FROM attempts "
                        "EXCEPT SELECT request_hash FROM ctx_grade"
                    )
                }
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *args):
        self._active_block = None
        self._started_here.clear()
        super().__exit__(*args)

    def _pinned(self, db, *, writable=True):
        row = db.execute("SELECT binding,seal FROM ctx_manifest").fetchall()
        _require(
            len(row) == 1 and row[0][0] == self._binding and (not writable or row[0][1] is None)
        )
        return row[0][1]

    @contextmanager
    def _write(self, *, after_stop=False, appendix=False):
        db = self._connection()
        with db:
            db.execute("BEGIN IMMEDIATE")
            self._pinned(db, writable=not appendix)
            if not after_stop:
                self._check_policy(db)
            yield db

    def _cursor(self, db):
        # Each scored slot counts only once. A new block cannot consume
        # capacity left over from an interrupted block.
        count = db.execute("SELECT count(*) FROM ctx_grade").fetchone()[0]
        return count // self._width if count < len(self._keys) else None

    def registration(self):
        db = self._connection()
        self._pinned(db)
        nonce = _digest(db.execute("SELECT nonce FROM ctx_manifest").fetchone()[0])
        return _hash([self.binding, nonce, str(self.directory.resolve())])

    def expose(self):
        """Persist this block's single open marker before reading any case."""
        _require(not self._registered)
        return self._open(None)

    def _open(self, expected):
        with self._write() as db:
            index = self._cursor(db)
            _require(index is not None and (not self._registered or index == expected))
            self._active_block = index
            return db.execute("INSERT OR IGNORE INTO ctx_opened VALUES (?)", (index,)).rowcount == 1

    def _check_reservation(self, db, digest):
        self._pinned(db)
        if self._prior:
            self._prior.difference_update(
                r[0] for r in db.execute("SELECT request_hash FROM ctx_grade")
            )
            _require(not self._prior)
        index = self._cursor(db)
        _require(not self._registered or self._active_block == index)
        _require(digest in self._order and self._order[digest] // self._width == index)
        _require(db.execute("SELECT 1 FROM ctx_opened WHERE block=?", (index,)).fetchone())
        _require(
            not db.execute(
                "SELECT 1 FROM attempts WHERE status!='SETTLED_ESTIMATE' LIMIT 1"
            ).fetchone()
        )

    def dispatch(self, request_id, *, authorize):
        """Irreversible local send permit. Network I/O never holds the lock."""
        key = _request_hash(request_id)
        with self._write() as db:
            _require(key in self._pending and key not in self._started_here)
            _require(
                db.execute("SELECT status FROM attempts WHERE request_hash=?", (key,)).fetchone()
                == ("RESERVED_OR_UNKNOWN",)
            )
            try:
                _permit(authorize)
            except BaseException:
                self._pending.pop(key, None)
                raise
            _require(db.execute("INSERT OR IGNORE INTO ctx_sent VALUES (?)", (key,)).rowcount == 1)
        self._started_here.add(key)
        return True

    def _return_digest(self, db, key, incoming, outgoing, limit):
        # Local consistency check, not proof of origin. The operator separately pins
        # the protected directory registration, release and manifest.
        nonce = _digest(db.execute("SELECT nonce FROM ctx_manifest").fetchone()[0])
        return _hash(["verified-usage-v1", self.binding, nonce, key, incoming, outgoing, limit])

    @staticmethod
    def _has_journal(db):
        return (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ctx_returned'"
            ).fetchone()
            is not None
        )

    def _returns(self, db):
        if not self._has_journal(db):
            return []
        rows = db.execute(
            "SELECT request_hash,incoming,outgoing,ceiling,digest FROM ctx_returned ORDER BY 1"
        ).fetchall()
        for key, incoming, outgoing, limit, digest in rows:
            _require(key in self._ids and type(limit) is int and 0 < limit <= 160)
            _require(type(incoming) is int and 0 < incoming <= 8192 - 160)
            self._usage_cost(incoming, outgoing, limit)
            _require(digest == self._return_digest(db, key, incoming, outgoing, limit))
            _require(
                db.execute(
                    "SELECT status FROM attempts JOIN ctx_sent USING(request_hash) "
                    "WHERE request_hash=?",
                    (key,),
                ).fetchone()
                == ("RESERVED_OR_UNKNOWN",)
            )
        return rows

    def _finish_return(self, db, key, incoming, outgoing, limit, digest):
        cost = self._usage_cost(incoming, outgoing, limit)
        self._settle_attempt(db, key, incoming, outgoing, cost)
        _require(
            db.execute(
                "DELETE FROM ctx_returned WHERE request_hash=? AND digest=?", (key, digest)
            ).rowcount
            == 1
        )
        return cost

    def settle(self, request_id, *, input_tokens, output_tokens):
        """Journal validated usage only. Never persist the provider response or prompt."""
        key = _request_hash(request_id)
        _require(key in self._started_here)
        self._started_here.remove(key)
        _require(type(input_tokens) is int and 0 < input_tokens <= 8192 - 160)
        if not self._has_journal(self._connection()):
            # Do not silently migrate historical ledgers or infer a missing receipt.
            return super().settle(
                request_id, input_tokens=input_tokens, output_tokens=output_tokens
            )
        limit = self._pending.pop(key, None)
        _require(type(limit) is int and 0 < limit <= 160)
        self._usage_cost(input_tokens, output_tokens, limit)
        with self._write(after_stop=True) as db:
            digest = self._return_digest(db, key, input_tokens, output_tokens, limit)
            row = (key, input_tokens, output_tokens, limit, digest)
            _require(
                db.execute(
                    "INSERT INTO ctx_returned SELECT ?,?,?,?,? WHERE EXISTS ("
                    "SELECT 1 FROM attempts JOIN ctx_sent USING(request_hash) "
                    "WHERE request_hash=? AND status='RESERVED_OR_UNKNOWN')",
                    (*row, key),
                ).rowcount
                == 1
            )
        with self._write(after_stop=True) as db:
            _require(self._returns(db) == [row])
            return self._finish_return(db, *row)

    def recover_metering(self, *, registration, authorize):
        """Operator-only, pinned recovery. Never create a call, grade or exposure.

        Use after the interrupted writer has stopped. Approval is checked both
        before reading and inside the settlement transaction. No receipt means
        no recovery: keep the reservation and abstain from further dispatch.
        """
        _permit(authorize)
        with self._write(after_stop=True) as db:
            _require(_digest(registration) == self.registration())
            self._inspect(db)
            rows = self._returns(db)
            _permit(authorize)
            for row in rows:
                self._finish_return(db, *row)
            return len(rows)

    def score(self, request_id, *, passed, limited):
        """Only called by the trusted reader, after the authoritative score commit."""
        return self.score_many(((request_id, passed, limited),))

    def score_many(self, decisions):
        """Commit one verified block or no scores, including conflicts late in a batch."""
        rows = tuple(decisions)
        with self._write(after_stop=True) as db:
            seen = set()
            for request_id, passed, limited in rows:
                key = _request_hash(request_id)
                _require(key not in seen)
                seen.add(key)
                self._score(db, key, passed, limited)
        return True

    def _score(self, db, key, passed, limited):
        _require(type(passed) is bool and type(limited) is bool and not (passed and limited))
        _require(
            key in self._ids
            and db.execute(
                "SELECT status FROM attempts JOIN ctx_sent USING(request_hash) "
                "WHERE request_hash=?",
                (key,),
            ).fetchone()
            == ("SETTLED_ESTIMATE",)
        )
        pair = (int(passed), int(limited))
        found = db.execute(
            "SELECT passed,limited FROM ctx_grade WHERE request_hash=?", (key,)
        ).fetchone()
        if found is not None:
            _require(found == pair)
        else:
            db.execute("INSERT INTO ctx_grade VALUES (?,?,?)", (key, *pair))

    def _inspect(self, db):
        seal = self._pinned(db, writable=False)
        actual = db.execute(
            "SELECT request_hash,status,input_tokens,output_tokens,cost_cny,reserved_fen "
            "FROM attempts ORDER BY 1"
        ).fetchall()
        attempts = []
        sent = {r[0] for r in db.execute("SELECT request_hash FROM ctx_sent")}
        opened = [r[0] for r in db.execute("SELECT block FROM ctx_opened ORDER BY block")]
        grades = db.execute(
            "SELECT request_hash,passed,limited FROM ctx_grade ORDER BY 1"
        ).fetchall()
        _require(
            opened == list(range(len(opened)))
            and len(opened) <= (len(self._keys) + self._width - 1) // self._width
        )
        _require(sent <= {r[0] for r in actual})
        for key, status, incoming, outgoing, cost, fen in actual:
            _require(key in self._order and self._order[key] // self._width in opened and fen == 2)
            if status == "SETTLED_ESTIMATE":
                _require(key in sent and type(incoming) is int and type(outgoing) is int)
                _require(cost == f"0.{2 * incoming + 8 * outgoing:06d}")
            else:
                _require(cost is None)
            attempts.append(
                dict(request_hash=key, status=status, input_tokens=incoming, output_tokens=outgoing)
            )
        receipts = []
        for key, passed, limited in grades:
            _require(passed in (0, 1) and limited in (0, 1))
            receipts.append(dict(request_hash=key, passed=bool(passed), limited=bool(limited)))
        scored = {r[0] for r in grades}
        _require(all(key in scored for key in self._keys[: max(0, len(opened) - 1) * self._width]))
        state = analyze(list(self._keys), attempts, receipts)
        digest = _hash([self._binding, opened, actual, sorted(sent), grades])
        pending = self._returns(db)
        if pending:
            digest = _hash([digest, pending])
        _require(seal is None or seal == digest)
        state.update(
            exposures=len(opened),
            dispatched=len(sent),
            reserved_unsent=len(actual) - len(sent),
            returned_unsettled=len(pending),
            sent_unknown=len(sent) - len(pending) - sum(r[1] == "SETTLED_ESTIMATE" for r in actual),
            reserved_fen=len(actual) * 2,
            sealed=seal is not None,
        )
        return state, digest

    def status(self):
        db = self._connection()
        with db:
            db.execute("BEGIN")
            return self._inspect(db)[0]

    def next_ids(self):
        db = self._connection()
        with db:
            db.execute("BEGIN")
            status, _ = self._inspect(db)
            stopped = db.execute("SELECT stopped FROM short_policy").fetchall() != [(0,)]
            if (
                stopped
                or status["sealed"]
                or status["complete"]
                or status["reserved_or_unknown"]
                or status["settled_without_receipt"]
            ):
                return ()
            offset = self._cursor(db) * self._width
            used = {r[0] for r in db.execute("SELECT request_hash FROM attempts")}
            return tuple(
                self._ids[k] for k in self._keys[offset : offset + self._width] if k not in used
            )

    def seal(self):
        """Close even an incomplete trial. Subsequent evidence is appendix-only."""
        with self._write(after_stop=True, appendix=True) as db:
            _, digest = self._inspect(db)
            db.execute("UPDATE ctx_manifest SET seal=? WHERE seal IS NULL", (digest,))
            return digest

    def append_late(self, request_id, *, digest):
        """Archive a trusted evidence fingerprint, never promote it to a score."""
        key = _request_hash(request_id)
        _digest(digest)
        with self._write(after_stop=True, appendix=True) as db:
            status, _ = self._inspect(db)
            _require(
                status["sealed"]
                and db.execute("SELECT 1 FROM ctx_sent WHERE request_hash=?", (key,)).fetchone()
            )
            inserted = db.execute(
                "INSERT OR IGNORE INTO ctx_late VALUES (?,?)", (key, digest)
            ).rowcount
            if not inserted:
                return "duplicate"
            count = db.execute(
                "SELECT count(*) FROM ctx_late WHERE request_hash=?", (key,)
            ).fetchone()[0]
            return "conflict" if count > 1 else "recorded"
