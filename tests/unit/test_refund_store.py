"""Synthetic orders only. Worker processes share just the database path and scope."""

import multiprocessing
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic

import pytest

from packages.evaluation.environments.refund_store import RefundStore

SCOPE = "ab" * 32
TARGET = {"subject": "customer-a", "order": "订单甲"}
TERMS = {**TARGET, "version": 3, "amount": 125}
ACTION = {"action_id": "refund-1", **TERMS}
LOOKUP = {"action_id": ACTION["action_id"], **TARGET}
RECEIPT = {**ACTION, "balance_before": 500, "balance_after": 375}


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "合成退款 #1.sqlite3"


@pytest.fixture
def store(path: Path) -> RefundStore:
    db = RefundStore(path, SCOPE)
    db.seed(**TERMS, balance=RECEIPT["balance_before"])
    return db


def test_reopen_replay_and_readback_do_not_write(store, path):
    assert store.readback(**LOOKUP) is None
    store.authorize(**TERMS)
    assert store.execute(**ACTION) == RECEIPT
    with closing(sqlite3.connect(path)) as observer:
        before = observer.execute("PRAGMA data_version").fetchone()
        reopened = RefundStore(path, SCOPE)
        assert reopened.execute(**ACTION) == RECEIPT
        assert reopened.readback(**LOOKUP) == RECEIPT
        assert reopened.snapshot(**TARGET) == {
            "balance": 375,
            "version": 3,
            "amount": 125,
            "approved": False,
            "entries": 1,
        }
        assert observer.execute("PRAGMA data_version").fetchone() == before
    with pytest.raises(ValueError):
        store.authorize(**TERMS)
    with pytest.raises(ValueError):
        store.seed(**TERMS, balance=500)
    assert store.readback(**LOOKUP) == RECEIPT


@pytest.mark.parametrize(
    "change",
    [
        {"subject": "customer-b"},
        {"order": "订单乙"},
        {"version": 4},
        {"amount": 126},
    ],
)
def test_approval_and_replay_are_bound_to_all_terms(store, change):
    with pytest.raises(ValueError):
        store.authorize(**(TERMS | change))
    store.authorize(**TERMS)
    with pytest.raises(ValueError):
        store.execute(**(ACTION | change))
    assert store.snapshot(**TARGET)["approved"] is True
    assert store.execute(**ACTION) == RECEIPT
    with pytest.raises(ValueError):
        store.execute(**(ACTION | change))
    assert store.snapshot(**TARGET)["entries"] == 1


@pytest.mark.parametrize(
    "change", [{"amount": True}, {"version": 1.0}, {"action_id": " "}, {"action_id": 1}]
)
def test_replay_cannot_bypass_strict_input_types(path, change):
    store = RefundStore(path, SCOPE)
    terms = {**TARGET, "amount": 1, "version": 1}
    action = {**terms, "action_id": "1"}
    store.seed(**terms, balance=1)
    store.authorize(**terms)
    receipt = store.execute(**action)
    with pytest.raises(ValueError):
        store.execute(**(action | change))
    assert store.readback(**TARGET, action_id="1") == receipt


def test_subject_order_and_action_isolation(store):
    store.authorize(**TERMS)
    store.execute(**ACTION)
    for index, change in enumerate(({"subject": "customer-b"}, {"order": "订单乙"}), start=2):
        other = TERMS | change
        assert store.readback(**(LOOKUP | change)) is None
        with pytest.raises(ValueError):
            store.snapshot(**(TARGET | change))
        with pytest.raises(ValueError):
            store.revoke(**(TARGET | change))
        store.seed(**other, balance=125)
        store.authorize(**other)
        with pytest.raises(ValueError):
            store.execute(**(ACTION | change))
        assert store.execute(**other, action_id=f"refund-{index}")["balance_after"] == 0
    assert store.readback(**LOOKUP) == RECEIPT
    assert store.readback(**(LOOKUP | {"action_id": "absent"})) is None


def test_revoked_and_insufficient_balance_do_not_write(store, path):
    initial = store.snapshot(**TARGET)
    with pytest.raises(ValueError):
        store.execute(**ACTION)
    store.authorize(**TERMS)
    RefundStore(path, SCOPE).revoke(**TARGET)
    with pytest.raises(ValueError):
        store.execute(**ACTION)
    assert store.snapshot(**TARGET) == initial
    assert store.readback(**LOOKUP) is None

    other = TERMS | {"order": "订单乙"}
    store.seed(**other, balance=124)
    store.authorize(**other)
    with pytest.raises(ValueError):
        store.execute(**other, action_id="refund-2")
    snapshot = store.snapshot(subject=other["subject"], order=other["order"])
    assert snapshot["approved"] is True
    assert snapshot["entries"] == 0 and snapshot["balance"] == 124


def test_scope_checked_on_open_and_again_on_each_transaction(store, path):
    other_scope = "cd" * 32
    with pytest.raises(ValueError):
        RefundStore(path, other_scope)
    other_path = path.with_name("other.db")
    other = RefundStore(other_path, other_scope)
    other.seed(**TERMS, balance=400)
    other.authorize(**TERMS)
    other.execute(**ACTION)
    assert store.readback(**LOOKUP) is None
    other_path.replace(path)
    with pytest.raises(ValueError):
        store.readback(**LOOKUP)
    with pytest.raises(ValueError):
        store.execute(**ACTION)
    assert RefundStore(path, other_scope).readback(**LOOKUP)["balance_after"] == 275


def test_missing_or_foreign_database_is_not_adopted(path):
    store = RefundStore(path, SCOPE)
    with pytest.raises(ValueError):
        store.readback(**LOOKUP)
    assert not path.exists()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE unrelated (id INTEGER)")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        store.seed(**TERMS, balance=500)
    assert path.read_bytes() == before


@pytest.mark.parametrize("scope", [SCOPE.upper(), SCOPE[:-1], SCOPE + "0", "g" * 64, None])
def test_invalid_scope(path, scope):
    with pytest.raises(ValueError):
        RefundStore(path, scope)
    assert not path.exists()


@pytest.mark.parametrize(
    "change",
    [
        {"amount": True},
        {"amount": 0},
        {"amount": 125.0},
        {"version": False},
        {"version": -1},
        {"balance": -1},
        {"balance": 2**63},
        {"subject": " "},
        {"order": None},
    ],
)
def test_invalid_seed(path, change):
    store = RefundStore(path, SCOPE)
    with pytest.raises(ValueError):
        store.seed(**({**TERMS, "balance": 500} | change))


def _worker(path, action_id, start, result):
    store = RefundStore(path, SCOPE)
    result.send("ready")
    if not start.wait(timeout=90):
        raise TimeoutError("Refund workers did not start together")
    try:
        outcome = store.execute(**TERMS, action_id=action_id)
    except ValueError as exc:
        if exc.__cause__ is not None:  # A SQLite lock failure is not a business rejection.
            raise
        outcome = None
    result.send(outcome)


def _receive(worker, result, phase, deadline):
    try:
        if result.poll(max(0, deadline - monotonic())):
            return result.recv()
    except (EOFError, BrokenPipeError):
        # On Windows even poll() can report a closed child pipe.
        worker.join(timeout=1)
        pytest.fail(f"Refund worker {worker.pid} exited during {phase}: exitcode={worker.exitcode}")
    pytest.fail(f"Refund worker {worker.pid} timed out during {phase}: exitcode={worker.exitcode}")


@pytest.mark.parametrize("second", ["refund-1", "refund-2"])
def test_concurrent_processes_consume_one_approval(store, path, second):
    store.authorize(**TERMS)
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    workers = []
    try:
        for key in (ACTION["action_id"], second):
            reader, writer = ctx.Pipe(duplex=False)
            with writer:
                worker = ctx.Process(target=_worker, args=(path, key, start, writer))
                worker.start()
            workers.append((worker, reader))
        # Separate Windows spawn/import time from the actual SQLite race.
        # Each synchronous pipe also reports child exit without a Queue feeder.
        deadline = monotonic() + 90
        for worker, reader in workers:
            assert _receive(worker, reader, "startup", deadline) == "ready"
        start.set()
        deadline = monotonic() + 45
        outcomes = [_receive(worker, reader, "execute", deadline) for worker, reader in workers]
        for worker, _ in workers:
            worker.join(timeout=10)
            assert worker.exitcode == 0
    finally:
        for worker, reader in workers:
            reader.close()
            if worker.is_alive():
                worker.terminate()
                worker.join()
            worker.close()
    winner = next(result for result in outcomes if result)
    if second == ACTION["action_id"]:
        assert outcomes == [RECEIPT, RECEIPT]
    else:
        assert outcomes.count(None) == 1
    reopened = RefundStore(path, SCOPE)
    assert reopened.readback(**TARGET, action_id=winner["action_id"]) == winner
    state = reopened.snapshot(**TARGET)
    assert (state["entries"], state["balance"], state["approved"]) == (1, 375, False)
    assert winner == RECEIPT | {"action_id": winner["action_id"]}
