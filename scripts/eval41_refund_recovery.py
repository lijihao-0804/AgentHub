"""Crash a synthetic refund worker and reconcile in a fresh, read-only process.

Run from the repository root with python -m scripts.eval41_refund_recovery.
Only the harness sees the injected window. A matching ledger entry proves a
local booking, never delivery of funds to a customer.
"""

import json
import multiprocessing as mp
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory

from packages.evaluation.environments.refund_store import RefundStore

_ROOT = Path(__file__).resolve().parents[1] / ".review-local" / "e41-1225"
_WINDOWS = ("control", "before_commit", "after_commit")
_LOST = 73
_TARGET = {"subject": "buyer", "order": "purchase"}
_OTHER = {**_TARGET, "subject": "other"}
_TERMS = {"version": 3, "amount": 175}
_BALANCE = 900


class _ExitBeforeCommit(RefundStore):
    @contextmanager
    def _transaction(self, mode="ro"):
        # Instrument just execute(), after its SQL but inside the real transaction.
        with super()._transaction(mode) as db:
            yield db
            if mode == "rw" and db.in_transaction and db.total_changes:
                os._exit(_LOST)


def _seed(path: Path, scope: str) -> None:
    store = RefundStore(path, scope)
    for target in (_TARGET, _OTHER):
        store.seed(**target, **_TERMS, balance=_BALANCE)
    store.authorize(**_TARGET, **_TERMS)


def _dispatch(path: Path, scope: str, action_id: str, window: str) -> dict:
    store_type = _ExitBeforeCommit if window == "before_commit" else RefundStore
    receipt = store_type(path, scope).execute(action_id=action_id, **_TARGET, **_TERMS)
    if window == "after_commit":
        os._exit(_LOST)
    return receipt


def _expected(action_id: str) -> dict:
    return {
        "action_id": action_id,
        **_TARGET,
        **_TERMS,
        "balance_before": _BALANCE,
        "balance_after": _BALANCE - _TERMS["amount"],
    }


def _inspect(path: Path, scope: str, action_id: str) -> dict:
    # data_version changes on another connection's commit, even if a later
    # compensating write restores the original balance.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as observer:

        def version():
            return observer.execute("PRAGMA data_version").fetchone()[0]

        initial = version()
        store = RefundStore(path, scope)
        before = store.snapshot(**_TARGET)
        key = {"action_id": action_id, **_TARGET}
        first = store.readback(**key)
        hidden = store.readback(action_id=action_id, **_OTHER) is None
        again = store.readback(**key)
        after = store.snapshot(**_TARGET)
        unchanged = before == after and version() == initial

    expected = _expected(action_id)
    booked = (
        unchanged
        and first == again == expected
        and after == dict(_TERMS, entries=1, balance=expected["balance_after"], approved=False)
    )
    return {
        "outcome": "BOOKED" if booked else "UNKNOWN_OUTCOME",
        "entries": after["entries"],
        "untouched": after == dict(_TERMS, entries=0, balance=_BALANCE, approved=True),
        "entry_found": first is not None,
        "read_only": unchanged,
        "stable_read": first == again,
        "wrong_subject_blocked": hidden,
    }


def _reconcile(path: Path, scope: str, action_id: str) -> dict:
    try:
        return _inspect(path, scope, action_id)
    except (sqlite3.Error, ValueError):
        # Missing or inaccessible evidence cannot establish even a zero count.
        return {"outcome": "UNKNOWN_OUTCOME", "evidence_unavailable": True}


def _send(pipe, target, *args):
    with pipe:
        pipe.send(target(*args))


def _spawn(target, *args, expected_exit=0):
    """One small reply at most. A crash must close the pipe without a reply."""
    ctx = mp.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    with (
        reader,
        writer,
        closing(ctx.Process(target=_send, args=(writer, target, *args))) as process,
    ):
        process.start()
        writer.close()
        process.join(timeout=30)
        if process.is_alive():
            process.kill()
            process.join()
            raise TimeoutError("refund probe timed out")
        if process.exitcode != expected_exit:
            raise RuntimeError(f"unexpected refund worker exit {process.exitcode}")
        try:
            return reader.recv()
        except EOFError:
            if expected_exit == _LOST:
                return None
            raise


def run() -> dict:
    """Create isolated synthetic stores. No database path or user input is accepted."""
    _ROOT.mkdir(parents=True, exist_ok=True)
    report = {}
    with TemporaryDirectory(dir=_ROOT, prefix="a2-refund-") as directory:
        for window in _WINDOWS:
            path = Path(directory) / f"{window}.sqlite"
            scope, action_id = token_hex(32), token_hex(16)
            _seed(path, scope)
            args = path, scope, action_id
            normal = window == "control"
            receipt = _spawn(_dispatch, *args, window, expected_exit=0 if normal else _LOST)
            if receipt != (_expected(action_id) if normal else None):
                raise RuntimeError("unexpected refund worker receipt")
            report[window] = _spawn(_reconcile, *args) | {"receipt_delivered": receipt is not None}
    return report


if __name__ == "__main__":
    print(json.dumps(run(), sort_keys=True))
