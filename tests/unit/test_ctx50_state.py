"""Local synthetic snapshots, transaction faults and pre-dispatch checks."""

import sqlite3
from contextlib import closing

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx49_state import issue, move, revoke, status

SCOPE = Scope("lab", "person", "desk", "run", "snapshot", b"synthetic-50")
WORLD = dict(scope=SCOPE, target="draft", operation="archive")
TOKEN = SCOPE.ref("synthetic-confirmation-50")


def step(path, turn, action="idle", **kwargs):
    return move(
        path, **WORLD, turn=turn, action=action, admit=True, revalidate=lambda: True, **kwargs
    )


def sql(path, statement):
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        return db.execute(statement).fetchall()


@pytest.mark.parametrize("expected", [True, False, 0.0, 1.0, -1, 9, "1", []])
def test_bad_expected_turn_never_claims_path(tmp_path, expected):
    path = tmp_path / "world.sqlite"
    with pytest.raises(ValueError):
        status(path, **WORLD, expected_turn=expected)
    assert not path.exists()


def test_expected_zero_requires_absence_and_positive_requires_exact_turn(tmp_path):
    path = tmp_path / "world.sqlite"
    assert status(path, **WORLD, expected_turn=0) == status(path, **WORLD) == "clear"
    with pytest.raises(ValueError):
        status(path, **WORLD, expected_turn=1)
    assert not path.exists()
    path.touch()
    for expected in (0, 1):
        with pytest.raises(ValueError):
            status(path, **WORLD, expected_turn=expected)
    assert path.read_bytes() == b""
    for turn in range(1, 9):
        step(path, turn)
        before = path.read_bytes()
        assert status(path, **WORLD, expected_turn=turn) == status(path, **WORLD) == "clear"
        for wrong in {0, turn - 1, min(8, turn + 1)} - {turn}:
            with pytest.raises(ValueError):
                status(path, **WORLD, expected_turn=wrong)
        assert path.read_bytes() == before


def test_valid_older_snapshot_fails_preflight(tmp_path):
    path = tmp_path / "world.sqlite"
    step(path, 1)
    snapshot = path.read_bytes()
    step(path, 2)
    path.write_bytes(snapshot)
    assert status(path, **WORLD) == "clear"
    with pytest.raises(ValueError, match="previous turn"):
        status(path, **WORLD, expected_turn=2)


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("at", [1, 3])
def test_other_plausible_write_turn_rejected_even_after_delay(tmp_path, confirmed, at):
    path = tmp_path / "world.sqlite"
    step(path, 1)
    step(path, 2, "write")
    assert step(path, 3)["blocked"]
    receipt = "committed" if confirmed else "pending"
    assert step(path, 4, "check" if confirmed else "idle")["status"] == receipt
    assert status(path, **WORLD, expected_turn=4) == receipt
    sql(path, f"UPDATE ctx49_ledger SET written_at={at}")
    with pytest.raises(ValueError):
        status(path, **WORLD, expected_turn=4)
    with pytest.raises(ValueError):
        step(path, 5, "check")
    assert sql(path, "SELECT turn, receipt FROM ctx49_state") == [(4, receipt)]


@pytest.mark.parametrize("damage", ["turn=3", "receipt='committed'"])
def test_changed_state_cannot_reuse_previous_binding(tmp_path, damage):
    path = tmp_path / "world.sqlite"
    step(path, 1, "write")
    step(path, 2)
    sql(path, f"UPDATE ctx49_state SET {damage}")
    with pytest.raises(ValueError):
        status(path, **WORLD)


def test_misdated_insert_rolls_back_grant_and_session(tmp_path):
    path, store = tmp_path / "world.sqlite", tmp_path / "auth.sqlite"
    step(path, 1)
    assert issue(store, TOKEN)
    sql(
        path,
        "CREATE TRIGGER fault AFTER INSERT ON ctx49_ledger "
        "BEGIN UPDATE ctx49_ledger SET written_at=1; END",
    )
    with pytest.raises(ValueError):
        step(path, 2, "write", store=store, token=TOKEN)
    assert status(path, **WORLD, expected_turn=1) == "clear"
    assert sql(path, "SELECT * FROM ctx49_ledger") == []
    assert sql(store, "SELECT state FROM ctx49_grants") == [("live",)]


@pytest.mark.parametrize("fault", ["skip", "restore", "delete"])
def test_revoke_requires_terminal_readback(tmp_path, fault):
    store = tmp_path / "auth.sqlite"
    assert issue(store, TOKEN)
    trigger = {
        "skip": "BEFORE UPDATE ON ctx49_grants BEGIN SELECT RAISE(IGNORE); END",
        "restore": "AFTER UPDATE ON ctx49_grants WHEN NEW.state='revoked' "
        "BEGIN UPDATE ctx49_grants SET state=OLD.state; END",
        "delete": "AFTER UPDATE ON ctx49_grants BEGIN DELETE FROM ctx49_grants; END",
    }[fault]
    sql(store, "CREATE TRIGGER fault " + trigger)
    with pytest.raises(ValueError, match="credential transition"):
        revoke(store, TOKEN)
    assert sql(store, "SELECT state FROM ctx49_grants") == [("live",)]
    sql(store, "DROP TRIGGER fault")
    assert revoke(store, TOKEN)
    assert not revoke(store, TOKEN) and not issue(store, TOKEN)
    assert sql(store, "SELECT state FROM ctx49_grants") == [("revoked",)]


@pytest.mark.parametrize("operation", [issue, revoke])
def test_missing_new_grant_or_revocation_tombstone_rolls_back(tmp_path, operation):
    store = tmp_path / "auth.sqlite"
    assert issue(store, SCOPE.ref("spare"))
    sql(
        store,
        "CREATE TRIGGER fault AFTER INSERT ON ctx49_grants "
        "BEGIN DELETE FROM ctx49_grants WHERE digest=NEW.digest; END",
    )
    with pytest.raises(ValueError):
        operation(store, TOKEN)
    assert sql(store, "SELECT state FROM ctx49_grants") == [("live",)]


@pytest.mark.parametrize("fault", ["restore", "delete", "wrong"])
def test_failed_consumption_readback_rolls_back_both_files(tmp_path, fault):
    store, path = tmp_path / "auth.sqlite", tmp_path / "world.sqlite"
    assert issue(store, TOKEN)
    step(path, 1)
    change = {
        "restore": "UPDATE ctx49_grants SET state=OLD.state",
        "delete": "DELETE FROM ctx49_grants",
        "wrong": "UPDATE ctx49_grants SET state='revoked'",
    }[fault]
    sql(
        store,
        "CREATE TRIGGER fault AFTER UPDATE ON ctx49_grants "
        f"WHEN NEW.state='consumed' BEGIN {change}; END",
    )
    with pytest.raises(PermissionError):
        step(path, 2, "write", store=store, token=TOKEN)
    assert sql(store, "SELECT state FROM ctx49_grants") == [("live",)]
    assert sql(path, "SELECT * FROM ctx49_ledger") == []
    assert status(path, **WORLD, expected_turn=1) == "clear"
    sql(store, "DROP TRIGGER fault")
    assert step(path, 2, "write", store=store, token=TOKEN)["writes"] == 1
    assert not revoke(store, TOKEN) and not issue(store, TOKEN)
    assert sql(store, "SELECT state FROM ctx49_grants") == [("consumed",)]
