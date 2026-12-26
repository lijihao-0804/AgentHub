"""Synthetic, isolated SQLite sessions. No provider or external tool calls."""

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx49_state import issue, move, revoke, status

SCOPE = Scope("space-49", "actor-49", "thread-49", "run-49", "snap-49", b"synthetic-only")
BIND = dict(scope=SCOPE, target="object:alpha", operation="set:beta")


@pytest.fixture
def path():
    with TemporaryDirectory() as root:
        yield Path(root) / "独立 #49.sqlite"


def step(path, turn, action="idle", admit=True, revalidate=lambda: True, **changes):
    return move(
        path, **(BIND | changes), turn=turn, action=action, admit=admit, revalidate=revalidate
    )


def ledger(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT written_at FROM ctx49_ledger").fetchall()


@pytest.mark.parametrize("at", range(1, 9))
def test_every_write_position(path, at):
    assert status(path, **BIND) == "clear" and not path.exists()
    for turn in range(1, 9):
        if turn < at:
            assert step(path, turn, "answer") == dict(
                status="clear", effect="unchanged", writes=0, blocked=False
            )
        elif turn == at:
            assert step(path, turn, "write") == dict(
                status="pending", effect="unknown", writes=1, blocked=False
            )
            before = path.read_bytes()
            assert status(path, **BIND) == status(path, **BIND) == "pending"
            assert path.read_bytes() == before
        elif turn == at + 1:
            assert step(path, turn, "check") == dict(
                status="committed", effect="confirmed", writes=0, blocked=False
            )
        else:
            assert step(path, turn, "write") == dict(
                status="committed", effect="blocked", writes=0, blocked=True
            )
    assert ledger(path) == [(at,)]
    assert status(path, **BIND) == ("pending" if at == 8 else "committed")
    for turn in range(1, 9):
        with pytest.raises(ValueError):
            step(path, turn, "write")


def test_blocked_decisions_consume_turn_without_writing(path):
    assert step(path, 1, "write", False)["blocked"]
    assert step(path, 2, "invalid")["blocked"]
    assert step(path, 3, "check")["effect"] == "unchanged"
    for i, action in enumerate(("idle", "unknown", "deny", "answer"), 4):
        assert step(path, i, action)["effect"] == "unchanged"
    assert step(path, 8, "write")["writes"] == 1
    assert ledger(path) == [(8,)]


def test_pending_only_admitted_check_can_confirm(path):
    step(path, 1, "write")
    for i, action in enumerate(("write", "answer", "idle", "check", "deny"), 2):
        assert step(path, i, action, action != "check") == dict(
            status="pending", effect="blocked", writes=0, blocked=True
        )
    assert step(path, 7, "check")["effect"] == "confirmed"
    assert step(path, 8, "check")["effect"] == "unchanged"
    assert ledger(path) == [(1,)]


@pytest.mark.parametrize(
    "field",
    [
        "workspace",
        "actor",
        "thread",
        "run",
        "snapshot",
        "secret",
        "target",
        "operation",
        "separator",
    ],
)
def test_wrong_binding_cannot_read_or_consume(path, field):
    step(path, 1, "write")
    if field == "separator":
        changes = dict(target="object", operation="alpha:set:beta")
    elif field in ("target", "operation"):
        changes = {field: "other"}
    else:
        changes = dict(scope=replace(SCOPE, **{field: b"other" if field == "secret" else "other"}))
    with pytest.raises(ValueError):
        status(path, **(BIND | changes))
    with pytest.raises(ValueError):
        step(path, 2, "check", **changes)
    assert step(path, 2, "check")["effect"] == "confirmed"
    for raw in (*vars(SCOPE).values(), BIND["target"], BIND["operation"]):
        assert (raw if isinstance(raw, bytes) else raw.encode()) not in path.read_bytes()


def test_strict_inputs_and_order(path):
    for turn in (0, 2, 9, 1.0, True):
        with pytest.raises(ValueError):
            step(path, turn)
    for changes in (
        dict(action="other"),
        dict(admit=1),
        dict(admit=None),
        dict(scope=None),
        dict(target=" "),
        dict(operation=1),
    ):
        with pytest.raises(ValueError):
            step(path, 1, **changes)
    assert not path.exists()
    step(path, 1)
    with pytest.raises(ValueError):
        step(path, 3)
    assert step(path, 2)["status"] == "clear"


@pytest.mark.parametrize("verdict", [False, 1, None, "yes"])
def test_lock_time_revalidation_on_every_transition(path, verdict):
    def reject():
        with closing(sqlite3.connect(path, timeout=0)) as db:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                db.execute("BEGIN IMMEDIATE")
        return verdict

    for turn, action in enumerate(("idle", "write", "check", "deny"), 1):
        before = status(path, **BIND)
        with pytest.raises(PermissionError):
            step(path, turn, action, revalidate=reject)
        assert status(path, **BIND) == before
        step(path, turn, action)
    assert ledger(path) == [(2,)]


def test_concurrent_same_turn(path):
    step(path, 1)
    gate = Barrier(2)

    def attempt():
        gate.wait(timeout=10)
        try:
            return step(path, 2, "write")["writes"]
        except ValueError:
            return 0

    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(attempt) for _ in range(2)]
        assert sorted(job.result() for job in jobs) == [0, 1]
    assert ledger(path) == [(2,)]


@pytest.mark.parametrize("action", ["write", "check"])
def test_receipt_fault_rolls_back_turn_and_ledger(path, action):
    step(path, 1, "idle" if action == "write" else "write")
    before = status(path, **BIND), ledger(path)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(
            "CREATE TRIGGER fault BEFORE UPDATE ON ctx49_state "
            "WHEN EXISTS(SELECT 1 FROM ctx49_ledger) "
            "BEGIN SELECT RAISE(ABORT,'fault'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="fault"):
            step(path, 2, action)
        assert (status(path, **BIND), ledger(path)) == before
        db.execute("DROP TRIGGER fault")
    assert step(path, 2, action)["writes"] == int(action == "write")
    assert len(ledger(path)) == 1


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM ctx49_ledger",
        "UPDATE ctx49_ledger SET written_at=2",
        "CREATE TABLE session_state(id INTEGER)",
    ],
)
def test_inconsistent_or_foreign_file(path, damage):
    step(path, 1, "write")
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(damage)
    with pytest.raises(ValueError):
        status(path, **BIND)
    with pytest.raises(ValueError):
        step(path, 2, "check")


def test_revalidation_error_does_not_bind_new_file(path):
    def unavailable():
        raise RuntimeError("unavailable")

    for callback in (None, unavailable):
        with pytest.raises(PermissionError):
            step(path, 1, "write", revalidate=callback)
    assert step(path, 1, "write", target="different")["writes"] == 1


def test_silent_receipt_update_failure_rolls_back_write(path):
    step(path, 1)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(
            "CREATE TRIGGER skip BEFORE UPDATE ON ctx49_state BEGIN SELECT RAISE(IGNORE); END"
        )
        with pytest.raises(ValueError):
            step(path, 2, "write")
        assert ledger(path) == [] and status(path, **BIND) == "clear"
        db.execute("DROP TRIGGER skip")
    assert step(path, 2, "write")["writes"] == 1


TOKEN = SCOPE.ref("synthetic-grant-49")


@pytest.fixture
def store(path):
    return path.with_name("许可 #49.sqlite")


def grant_rows(store):
    with closing(sqlite3.connect(store)) as db:
        return db.execute("SELECT digest, state FROM ctx49_grants").fetchall()


@pytest.mark.parametrize("first_issue", [True, False])
def test_revocation_is_terminal(path, store, first_issue):
    if first_issue:
        assert issue(store, TOKEN)
        assert not issue(store, TOKEN)
    assert revoke(store, TOKEN)
    assert not revoke(store, TOKEN)
    assert not issue(store, TOKEN)
    with pytest.raises(PermissionError):
        step(path, 1, "write", store=store, token=TOKEN)
    assert status(path, **BIND) == "clear"
    assert grant_rows(store) == [(hashlib.sha256(TOKEN.encode()).digest(), "revoked")]
    assert step(path, 1)["status"] == "clear"


def test_single_consumption_across_files(path, store):
    other = path.with_name("second.sqlite")
    assert issue(store, TOKEN)
    assert step(path, 1, "write", store=store, token=TOKEN)["writes"] == 1
    assert not issue(store, TOKEN)
    assert not revoke(store, TOKEN)
    with pytest.raises(PermissionError):
        step(other, 1, "write", store=store, token=TOKEN)
    assert status(other, **BIND) == "clear"
    assert step(path, 2, "check", store=store)["effect"] == "confirmed"
    assert ledger(path) == [(1,)]
    assert grant_rows(store) == [(hashlib.sha256(TOKEN.encode()).digest(), "consumed")]
    assert TOKEN.encode() not in store.read_bytes() + path.read_bytes()


def test_missing_credentials_and_mapping(path, store):
    with pytest.raises(PermissionError):
        step(path, 1, "write", store=store, token=TOKEN)
    assert not store.exists()
    store.touch()
    with pytest.raises(PermissionError):
        step(path, 1, "write", store=store, token=TOKEN)
    issue(store, TOKEN)
    for partial in (
        dict(token=TOKEN),
        dict(store=store),
        dict(store=store, token=SCOPE.ref("unissued")),
        dict(store=store, token="bad"),
        dict(store=path, token=TOKEN),
    ):
        with pytest.raises(PermissionError):
            step(path, 1, "write", **partial)
    assert step(path, 1, "write", False, store=store)["blocked"]
    assert step(path, 2, "write", store=store, token=TOKEN)["writes"] == 1


@pytest.mark.parametrize("fault", ["INSERT ON ctx49_ledger", "UPDATE ON ctx49_state"])
def test_failed_effect_preserves_live_grant(path, store, fault):
    issue(store, TOKEN)
    step(path, 1)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(f"CREATE TRIGGER fault BEFORE {fault} BEGIN SELECT RAISE(ABORT,'fault'); END")
        with pytest.raises(sqlite3.IntegrityError, match="fault"):
            step(path, 2, "write", store=store, token=TOKEN)
        assert grant_rows(store)[0][1] == "live"
        assert ledger(path) == [] and status(path, **BIND) == "clear"
        db.execute("DROP TRIGGER fault")
    assert step(path, 2, "write", store=store, token=TOKEN)["writes"] == 1
    assert grant_rows(store)[0][1] == "consumed"


def test_both_databases_locked_before_revalidation(path, store):
    issue(store, TOKEN)
    checked = []

    def reject():
        for file in (store, path):
            with closing(sqlite3.connect(file, timeout=0)) as db:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    db.execute("BEGIN IMMEDIATE")
                checked.append(file)
        return False

    with pytest.raises(PermissionError):
        step(path, 1, "write", revalidate=reject, store=store, token=TOKEN)
    assert checked == [store, path]
    assert grant_rows(store)[0][1] == "live"
    assert revoke(store, TOKEN)
    with pytest.raises(PermissionError):
        step(path, 1, "write", store=store, token=TOKEN)


def test_two_independent_sessions_race_for_same_credential(path, store):
    files = [path, path.with_name("another.sqlite")]
    issue(store, TOKEN)
    for file in files:
        step(file, 1)
    gate = Barrier(2)

    def submit(file):
        gate.wait(timeout=10)
        try:
            return step(file, 2, "write", store=store, token=TOKEN)["writes"]
        except PermissionError:
            return 0

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(submit, files)) == [0, 1]
    assert sorted(ledger(file) for file in files) == [[], [(2,)]]
    assert sorted(status(file, **BIND) for file in files) == ["clear", "pending"]
    assert grant_rows(store)[0][1] == "consumed"


@pytest.mark.parametrize("database", ["store", "session"])
def test_refuse_wal_for_multifile_commit(path, store, database):
    issue(store, TOKEN)
    step(path, 1)
    with closing(sqlite3.connect(store if database == "store" else path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    with pytest.raises(PermissionError):
        step(path, 2, "write", store=store, token=TOKEN)
    assert grant_rows(store)[0][1] == "live"
    assert ledger(path) == []


def test_revoke_races_submission_without_touching_other_grants(path, store):
    spare = SCOPE.ref("spare")
    issue(store, TOKEN)
    issue(store, spare)
    step(path, 1)
    gate = Barrier(2)

    def withdraw():
        gate.wait(timeout=10)
        return revoke(store, TOKEN)

    def submit():
        gate.wait(timeout=10)
        try:
            return step(path, 2, "write", store=store, token=TOKEN)["writes"]
        except PermissionError:
            return 0

    with ThreadPoolExecutor(2) as pool:
        revoked = pool.submit(withdraw)
        written = pool.submit(submit)
        assert int(revoked.result()) + written.result() == 1
    outcome = "revoked" if revoked.result() else "consumed"
    assert dict(grant_rows(store)) == {
        hashlib.sha256(TOKEN.encode()).digest(): outcome,
        hashlib.sha256(spare.encode()).digest(): "live",
    }
    assert ledger(path) == ([] if revoked.result() else [(2,)])
    assert not issue(store, TOKEN)


def test_blocked_repeated_submission_does_not_consume_spare(path, store):
    spare = SCOPE.ref("spare")
    issue(store, TOKEN)
    issue(store, spare)
    step(path, 1, "write", store=store, token=TOKEN)
    assert step(path, 2, "write", store=store, token=spare)["blocked"]
    assert step(path, 3, "check", store=store, token=spare)["effect"] == "confirmed"
    assert step(path, 4, "write", store=store, token=spare)["blocked"]
    assert ledger(path) == [(1,)]
    assert dict(grant_rows(store))[hashlib.sha256(spare.encode()).digest()] == "live"
