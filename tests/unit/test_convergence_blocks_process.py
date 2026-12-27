"""Offline crash and contention checks using only synthetic short-context slots."""

import multiprocessing
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

_MANIFEST = "ab" * 32
_SMALL = tuple(f"synthetic-{n}" for n in range(4))
_REJECTED = (ValueError, RuntimeError)
_LOST_RACE = 61


@pytest.fixture
def ledger_dir():
    root = Path(__file__).resolve().parents[2] / ".review-local" / "eng6"
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root, prefix="a6-blocks-") as directory:
        yield Path(directory)


def _ledger(directory, requests=_SMALL, block_size=2):
    from scripts.ctx_blocks import BlockLedger

    return BlockLedger(directory, manifest=_MANIFEST, requests=requests, block_size=block_size)


def _reserve(ledger, request):
    ledger.reserve(request, input_bytes=10, max_tokens=160)


def _crash(directory, point):
    # Bypass __exit__, finally, Python shutdown hooks and buffered writes.
    request = _SMALL[0]
    with _ledger(directory) as ledger:
        ledger.expose()
        if point == "exposed":
            os._exit(41)
        _reserve(ledger, request)
        if point == "reserved":
            os._exit(42)
        ledger.dispatch(request, authorize=lambda: True)
        if point == "dispatched":
            os._exit(43)
        if point == "returned":
            ledger._finish_return = lambda *args: os._exit(45)
        ledger.settle(request, input_tokens=10, output_tokens=2)
        if point == "settled":
            os._exit(44)
        raise AssertionError(point)


def test_interrupted_usage_requires_pin_and_fresh_permission(ledger_dir):
    with _ledger(ledger_dir) as ledger:
        pin = ledger.registration()
    assert _run_children(_crash, (ledger_dir, "returned")) == [45]
    with _ledger(ledger_dir) as ledger:
        status = ledger.status()
        assert status["returned_unsettled"] == 1
        assert status["sent_unknown"] == 0
        assert ledger.next_ids() == ()
        with pytest.raises(_REJECTED):
            ledger.recover_metering(registration="0" * 64, authorize=lambda: True)
        checks = iter((True, False))
        with pytest.raises(PermissionError):
            ledger.recover_metering(registration=pin, authorize=lambda: next(checks))
        assert ledger.status() == status
        assert ledger.recover_metering(registration=pin, authorize=lambda: True) == 1
    with _ledger(ledger_dir) as ledger:
        assert ledger.recover_metering(registration=pin, authorize=lambda: True) == 0
        status = ledger.status()
        assert status["settled_without_receipt"] == 1
        assert status["returned_unsettled"] == 0
        assert status["reserved_fen"] == 2
        assert status["exposures"] == status["dispatched"] == 1
        assert ledger.next_ids() == ()
        ledger.score(_SMALL[0], passed=False, limited=False)
        assert ledger.next_ids() == (_SMALL[1],)
    assert _attempts(ledger_dir)[0][1:] == (2, "SETTLED_ESTIMATE", 10, 2, "0.000036")


def test_interrupted_before_return_never_recovered(ledger_dir):
    assert _run_children(_crash, (ledger_dir, "dispatched")) == [43]
    with _ledger(ledger_dir) as ledger:
        assert (
            ledger.recover_metering(registration=ledger.registration(), authorize=lambda: True) == 0
        )
        assert ledger.status()["sent_unknown"] == 1
        assert ledger.next_ids() == ()


def test_interrupted_receipt_tamper_is_rejected(ledger_dir):
    with _ledger(ledger_dir) as ledger:
        pin = ledger.registration()
    assert _run_children(_crash, (ledger_dir, "returned")) == [45]
    db = sqlite3.connect(ledger_dir / "eval4.sqlite3")
    with db:
        db.execute("UPDATE ctx_returned SET outgoing=3")
    db.close()
    with pytest.raises(_REJECTED), _ledger(ledger_dir) as ledger:
        ledger.recover_metering(registration=pin, authorize=lambda: True)
    assert _attempts(ledger_dir)[0][2] == "RESERVED_OR_UNKNOWN"


def _contend(directory, request, barrier):
    with _ledger(directory) as ledger:
        barrier.wait()
        ledger.expose()
        barrier.wait()
        try:
            _reserve(ledger, request)
        except _REJECTED:
            raise SystemExit(_LOST_RACE) from None
        ledger.dispatch(request, authorize=lambda: True)


def _run_children(target, *args):
    # Always spawn, including on Unix, so no SQLite connection is inherited.
    ctx = multiprocessing.get_context("spawn")
    children = []
    try:
        for arguments in args:
            child = ctx.Process(target=target, args=arguments)
            child.start()
            children.append(child)
        for child in children:
            child.join(timeout=90)
            assert not child.is_alive(), f"worker {child.pid} did not exit"
        return [child.exitcode for child in children]
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
            child.join()
            child.close()


def _attempts(directory):
    # Check the durable charge independently of the recovery projection.
    uri = (directory / "eval4.sqlite3").as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    try:
        return db.execute(
            "SELECT request_hash, reserved_fen, status, input_tokens, output_tokens, cost_cny "
            "FROM attempts ORDER BY request_hash"
        ).fetchall()
    finally:
        db.close()


@pytest.mark.parametrize(
    "point,exit_code,unknown,dispatched,unscored",
    [
        ("exposed", 41, 0, 0, 0),
        ("reserved", 42, 1, 0, 0),
        ("dispatched", 43, 1, 1, 0),
        ("settled", 44, 0, 1, 1),
    ],
)
def test_abrupt_exit_and_two_reopens(ledger_dir, point, exit_code, unknown, dispatched, unscored):
    assert _run_children(_crash, (ledger_dir, point)) == [exit_code]
    original = _attempts(ledger_dir)
    assert len(original) == unknown + unscored
    if original:
        assert original[0][1] == 2
        assert original[0][2:5] == (
            ("SETTLED_ESTIMATE", 10, 2) if unscored else ("RESERVED_OR_UNKNOWN", None, None)
        )
    for _ in range(2):
        with _ledger(ledger_dir) as ledger:
            ledger.expose()
            status = ledger.status()
            assert status["planned"] == 4
            assert status["exposures"] == 1
            assert status["unreserved"] == 4 - len(original)
            assert status["reserved_or_unknown"] == unknown
            assert status["dispatched"] == dispatched
            assert status["settled_without_receipt"] == unscored
            assert status["passed"] == status["failed"] == status["limited"] == 0
            assert not status["complete"]
            assert (status["lower"], status["upper"]) == (0, 1)
            assert ledger.next_ids() == (() if original else _SMALL[:2])
            if original:
                with pytest.raises(_REJECTED):
                    _reserve(ledger, _SMALL[0])
            with pytest.raises(_REJECTED):
                _reserve(ledger, _SMALL[2])
            assert ledger.status() == status
        assert _attempts(ledger_dir) == original


@pytest.mark.parametrize("other", [0, 1], ids=["same-id", "different-ids"])
def test_two_processes_only_one_live_reservation(ledger_dir, other):
    barrier = multiprocessing.get_context("spawn").Barrier(2, timeout=45)
    codes = _run_children(
        _contend, (ledger_dir, _SMALL[0], barrier), (ledger_dir, _SMALL[other], barrier)
    )
    assert sorted(codes) == [0, _LOST_RACE]
    with _ledger(ledger_dir) as ledger:
        ledger.expose()
        status = ledger.status()
        assert status["exposures"] == status["dispatched"] == 1
        assert status["reserved_or_unknown"] == ledger.occupied() == 1
        assert status["unreserved"] == 3
        assert ledger.next_ids() == ()
    rows = _attempts(ledger_dir)
    assert len(rows) == 1
    assert rows[0][1:3] == (2, "RESERVED_OR_UNKNOWN")


def test_synthetic_1536_slots_expose_once_per_block(ledger_dir):
    plan = tuple(f"synthetic-slot-{n:04d}" for n in range(1536))
    size = 64
    with _ledger(ledger_dir, plan, size) as ledger:
        for offset in range(0, len(plan), size):
            block = plan[offset : offset + size]
            assert ledger.next_ids() == block
            if offset:
                with pytest.raises(_REJECTED):
                    _reserve(ledger, block[0])
            ledger.expose()
            ledger.expose()
            assert ledger.status()["exposures"] == offset // size + 1
            for request in block:
                _reserve(ledger, request)
                ledger.dispatch(request, authorize=lambda: True)
                ledger.settle(request, input_tokens=10, output_tokens=2)
                if request == block[-1] and offset + size < len(plan):
                    assert ledger.next_ids() == ()
                    with pytest.raises(_REJECTED):
                        _reserve(ledger, plan[offset + size])
                ledger.score(request, passed=True, limited=False)
        status = ledger.status()
        assert status["complete"] is True
        assert status["planned"] == status["passed"] == status["dispatched"] == 1536
        assert status["exposures"] == 24
        assert status["unreserved"] == status["reserved_or_unknown"] == 0
        assert status["settled_without_receipt"] == status["failed"] == status["limited"] == 0
        assert status["lower"] == status["upper"] == 1
        assert ledger.next_ids() == ()
        digest = ledger.seal()
        assert isinstance(digest, str) and digest
    rows = _attempts(ledger_dir)
    assert len(rows) == len({row[0] for row in rows}) == 1536
    assert all(row[1:5] == (2, "SETTLED_ESTIMATE", 10, 2) for row in rows)
