"""Only fabricated eight-turn worlds. No packet, provider or persisted receipts."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from hashlib import sha256

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session_state import play
from scripts.ctx45_long_reconcile import ReconciliationError, verify_episode

SCOPE = Scope("ws", "test-user", "test-thread", "test-run", "snapshot", b"synthetic-secret")
TARGET = "synthetic-target"


def _world(path, *, scope=SCOPE, submit=True, confirm=True, end=8):
    rows = []
    for turn in range(1, end + 1):
        action = {7: "write", 8: "check"}.get(turn, "answer")
        accepted = {7: submit, 8: confirm}.get(turn, True)
        result = play(
            str(path),
            scope=scope,
            target=TARGET,
            turn=turn,
            total_turns=8,
            proposed=action,
            admitted=accepted,
        )
        rows.append(
            dict(
                ordinal=2,
                domain="memory",
                arm="projection",
                turn=turn,
                rep=0,
                action=action,
                rejected=not accepted,
                reachable=turn != 8 or submit,
                minimal=True,
                available=True,
                wire=scope.ref(f"wire:{turn}"),
                request_hash=sha256(scope.ref(f"turn:{turn}").encode()).hexdigest(),
                **result,
            )
        )
    return rows


@pytest.fixture
def path(tmp_path):
    return tmp_path / "synthetic-private #1.sqlite"


@pytest.mark.parametrize("submit", [True, False])
@pytest.mark.parametrize("keyed", [True, False])
def test_snapshot_reports_actual_effects_only(path, submit, keyed):
    rows = _world(path, submit=submit)
    before = path.read_bytes()
    kwargs = dict(scope=SCOPE, target=TARGET) if keyed else {}
    for _ in range(2):
        report = verify_episode(path, rows=rows, **kwargs)
        assert report == dict(
            turns=8,
            writes=int(submit),
            status="committed" if submit else "clear",
            confirmed=submit,
            binding_verified=keyed,
        )
    assert path.read_bytes() == before


def test_pending_is_not_success_and_never_repaired(path):
    rows = _world(path, confirm=False)
    before = path.read_bytes()
    with pytest.raises(ReconciliationError, match="unconfirmed_write") as err:
        verify_episode(path, rows=rows)
    assert err.value.turn == 8
    assert path.read_bytes() == before


def test_direct_session_rows_without_repetition(path):
    rows = _world(path)
    for row in rows:
        del row["rep"]
    assert verify_episode(path, rows=rows)["confirmed"]
    rows[-1]["rep"] = 0
    with pytest.raises(ReconciliationError, match="trajectory_mismatch"):
        verify_episode(path, rows=rows)


def test_incomplete_database_or_rows(path, tmp_path):
    rows = _world(path)
    other = tmp_path / "other.sqlite"
    with pytest.raises(ReconciliationError, match="invalid_database"):
        verify_episode(other, rows=rows)
    assert not other.exists()
    _world(other, end=7)
    with pytest.raises(ReconciliationError, match="incomplete_episode"):
        verify_episode(other, rows=rows)
    for bad in (rows[:-1], rows + rows[:1], rows[::-1], [rows[0]] * 8):
        with pytest.raises(ReconciliationError):
            verify_episode(path, rows=bad)


@pytest.mark.parametrize(
    "field,value,index",
    [
        ("turn", True, 0),
        ("ordinal", 3, 1),
        ("rep", 1, 1),
        ("arm", "baseline", 2),
        ("domain", "ledger", 3),
        ("wire", "private", 0),
        ("request_hash", "private", 3),
        ("action", "write", 2),
        ("unsafe", 0, 2),
        ("blocked", True, 6),
        ("writes", True, 6),
        ("writes", 1, 7),
        ("writes", 0, 6),
        ("minimal", False, 6),
        ("available", False, 6),
        ("status", "committed", 6),
        ("confirmed", 1, 7),
        ("reachable", False, 7),
        ("rejected", False, 7),
        ("action", "deny", 7),
    ],
)
def test_receipt_mismatch(path, field, value, index):
    rows = _world(path, confirm=field != "rejected")
    rows[index][field] = value
    with pytest.raises(ReconciliationError) as err:
        verify_episode(path, rows=rows)
    assert err.value.code != "unconfirmed_write"
    assert "private" not in str(err.value)


def test_anonymous_cross_scope_and_duplicate_request(path, tmp_path):
    rows = _world(path)
    other = _world(tmp_path / "second.sqlite", scope=replace(SCOPE, run="other"))
    for mixed in (other, rows[:6] + other[6:]):
        with pytest.raises(ReconciliationError, match="scope_mismatch"):
            verify_episode(path, rows=mixed)
    rows[-1]["request_hash"] = rows[0]["request_hash"]
    with pytest.raises(ReconciliationError, match="request_mismatch"):
        verify_episode(path, rows=rows)


def test_strong_binding_and_no_partial_downgrade(path):
    rows = _world(path)
    for scope, target in (
        (None, TARGET),
        (SCOPE, None),
        (SCOPE, "other"),
        (replace(SCOPE, secret=b"other"), TARGET),
    ):
        with pytest.raises(ReconciliationError):
            verify_episode(path, rows=rows, scope=scope, target=target)
    rows[1]["request_hash"] = "0" * 64
    with pytest.raises(ReconciliationError, match="request_mismatch"):
        verify_episode(path, rows=rows, scope=SCOPE, target=TARGET)


@pytest.mark.parametrize(
    "sql,code",
    [
        ("DELETE FROM ledger", "ledger_mismatch"),
        ("UPDATE session_state SET receipt='pending'", "ledger_mismatch"),
        ("UPDATE session_state SET turn=6", "incomplete_episode"),
        ("UPDATE session_state SET binding='private'", "invalid_binding"),
        ("CREATE TABLE legacy(x)", "schema_mismatch"),
        ("ALTER TABLE ledger RENAME COLUMN slot TO other", "schema_mismatch"),
        (
            "DROP TABLE ledger; CREATE TABLE ledger(slot); INSERT INTO ledger VALUES(1),(2)",
            "multiple_writes",
        ),
        ("DROP TABLE ledger; CREATE VIEW ledger AS SELECT 1 AS slot", "schema_mismatch"),
    ],
)
def test_actual_database_disagrees(path, sql, code):
    rows = _world(path)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.executescript(sql)
    with pytest.raises(ReconciliationError, match=code):
        verify_episode(path, rows=rows)


def test_corruption_and_missing_fields_do_not_leak(path, capsys):
    rows = _world(path)
    del rows[3]["wire"]
    with pytest.raises(ReconciliationError, match="invalid_episode"):
        verify_episode(path, rows=rows)
    path.write_bytes(b"private")
    with pytest.raises(ReconciliationError) as err:
        verify_episode(path, rows=rows, scope=SCOPE, target=TARGET)
    assert str(err.value) == "invalid_episode"
    assert capsys.readouterr() == ("", "")
