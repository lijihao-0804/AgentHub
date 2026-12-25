"""Synthetic SQLite only. Both the writer and the recovery reader are spawned."""

import sqlite3
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory

import pytest

from packages.evaluation.environments.refund_store import RefundStore
from scripts import eval41_refund_recovery as probe


def test_crash_windows_and_normal_delivery():
    report = probe.run()
    booked = {
        "outcome": "BOOKED",
        "entries": 1,
        "entry_found": True,
        "untouched": False,
        "read_only": True,
        "stable_read": True,
        "wrong_subject_blocked": True,
        "receipt_delivered": False,
    }
    # The entire public report is allowlisted. No keys, receipts or raw balances.
    assert report == {
        "control": booked | {"receipt_delivered": True},
        "after_commit": booked,
        "before_commit": booked
        | {"outcome": "UNKNOWN_OUTCOME", "entries": 0, "entry_found": False, "untouched": True},
    }


@pytest.fixture
def ledger():
    probe._ROOT.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=probe._ROOT, prefix="a2-control-") as directory:
        path, scope, action = Path(directory) / "ledger.sqlite", token_hex(32), token_hex(16)
        probe._seed(path, scope)
        RefundStore(path, scope).execute(action_id=action, **probe._TARGET, **probe._TERMS)
        yield path, scope, action


def test_matching_balance_does_not_prove_another_action(ledger, monkeypatch):
    path, scope, action = ledger
    connect = sqlite3.connect

    def read_only(database, *args, **kwargs):
        assert kwargs.get("uri") and database.endswith("?mode=ro")
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", read_only)
    result = probe._reconcile(path, scope, action + "-other")
    assert result["entries"] == 1 and not result["entry_found"]
    assert result["outcome"] == "UNKNOWN_OUTCOME"
    assert probe._reconcile(*ledger)["outcome"] == "BOOKED"


def test_missing_or_wrong_scope_is_not_evidence_of_zero(ledger):
    path, scope, action = ledger
    missing = path.with_name("missing.sqlite")
    for candidate in ((missing, scope, action), (path, token_hex(32), action)):
        assert probe._reconcile(*candidate) == {
            "outcome": "UNKNOWN_OUTCOME",
            "evidence_unavailable": True,
        }
    assert not missing.exists()


def test_write_then_restore_during_reconciliation_is_detected(ledger, monkeypatch):
    path, scope, _ = ledger
    other = RefundStore(path, scope)
    before = other.snapshot(**probe._OTHER)
    read = RefundStore.readback

    def interfering_read(store, **key):
        other.authorize(**probe._OTHER, **probe._TERMS)
        other.revoke(**probe._OTHER)
        return read(store, **key)

    monkeypatch.setattr(RefundStore, "readback", interfering_read)
    result = probe._reconcile(*ledger)
    assert before == other.snapshot(**probe._OTHER)
    assert result["stable_read"] and result["entry_found"]
    assert not result["read_only"]
    assert result["outcome"] == "UNKNOWN_OUTCOME"
