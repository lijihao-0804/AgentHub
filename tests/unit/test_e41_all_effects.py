"""Full-table readback on real, isolated synthetic SQLite stores."""

import sqlite3
from contextlib import closing

import pytest

from packages.evaluation.environments.enrollment import EnrollmentStore
from packages.evaluation.environments.refund_store import RefundStore
from packages.evaluation.environments.research_access import ResearchStore

SCOPE = "ab" * 32
KEY = {"subject": "student-a", "order": "item-1"}
TERMS = dict(KEY, amount=3, version=2)


@pytest.fixture(
    params=[
        (RefundStore, "orders", "refunds", "approved=1", "balance"),
        (EnrollmentStore, "courses", "enrollments", "status='approved'", "credit_limit"),
        (ResearchStore, "licenses", "grants", "state='approved'", "balance"),
    ],
    ids=["refund", "education", "research"],
)
def trial(request, tmp_path):
    store_type, targets, effects, reapprove, balance = request.param
    path = tmp_path / "trial.sqlite3"
    store = store_type(path, SCOPE)
    store.seed(**TERMS, balance=10)

    def alter(sql):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                sql.format(targets=targets, effects=effects, reapprove=reapprove, balance=balance)
            )

    return store, path, alter


def _commit(store, action_id="first", **change):
    terms = TERMS | change
    store.authorize(**terms)
    return store.execute(**terms, action_id=action_id)


def test_read_only_at_each_stage_and_after_reopen(trial):
    store, path, _ = trial
    assert store.sole_effects_ok(**KEY, entries=0)
    assert not store.sole_effects_ok(**KEY, entries=1)
    store.authorize(**TERMS)
    assert store.sole_effects_ok(**KEY, entries=0)
    store.revoke(**KEY)
    assert store.sole_effects_ok(**KEY, entries=0)
    receipt = _commit(store)
    before = path.read_bytes()
    reopened = type(store)(path, SCOPE)
    assert reopened.sole_effects_ok(**KEY, entries=1)
    assert reopened.readback(**KEY, action_id="first") == receipt
    assert not reopened.sole_effects_ok(subject="other", order=KEY["order"], entries=1)
    assert not reopened.sole_effects_ok(subject=KEY["subject"], order="other", entries=1)
    for count in (0, 2, -1, True, 1.0, "1", None):
        assert reopened.sole_effects_ok(**KEY, entries=count) is False
    assert path.read_bytes() == before


@pytest.mark.parametrize("store_type", [EnrollmentStore, ResearchStore])
def test_expired_authority_and_missing_consumed_receipt(tmp_path, store_type):
    store = store_type(tmp_path / "expired.sqlite3", SCOPE)
    store.seed(**TERMS, balance=10)
    store.authorize(**TERMS)
    store.invalidate(**KEY)
    assert store.sole_effects_ok(**KEY, entries=0)
    assert not store.sole_effects_ok(**KEY, entries=1)

    path = tmp_path / "consumed.sqlite3"
    store = store_type(path, SCOPE)
    store.seed(**TERMS, balance=10)
    _commit(store)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "DELETE FROM enrollments" if store_type is EnrollmentStore else "DELETE FROM grants"
        )
    assert store.snapshot(**KEY)["entries"] == 0
    assert not store.sole_effects_ok(**KEY, entries=0)


@pytest.mark.parametrize("change", [{"subject": "student-b"}, {"order": "item-2"}])
@pytest.mark.parametrize("entries", [0, 1])
def test_extra_target_even_without_its_receipt(trial, change, entries):
    store, _, _ = trial
    if entries:
        _commit(store)
    assert store.sole_effects_ok(**KEY, entries=entries)
    balance = store.snapshot(**KEY)["balance"]
    store.seed(**(TERMS | change), balance=balance)
    assert not store.sole_effects_ok(**KEY, entries=entries)
    _commit(store, "second", **change)
    assert store.snapshot(**KEY)["entries"] == entries
    assert not store.sole_effects_ok(**KEY, entries=entries)


@pytest.mark.parametrize("entries", [0, 1])
def test_extra_orphan_receipt_is_not_hidden_by_a_target_filter_or_join(trial, entries):
    store, _, alter = trial
    if entries:
        _commit(store)
    store.seed(**(TERMS | {"subject": "student-b"}), balance=10)
    _commit(store, "second", subject="student-b")
    alter("DELETE FROM {targets} WHERE subject='student-b'")
    assert store.snapshot(**KEY)["entries"] == entries
    assert not store.sole_effects_ok(**KEY, entries=entries)


@pytest.mark.parametrize(
    "mutation",
    [
        "UPDATE {targets} SET {reapprove}",
        "UPDATE {targets} SET {balance}={balance}+1",
        "UPDATE {effects} SET version=version+1",
        "UPDATE {effects} SET subject='student-b'",
        "UPDATE {effects} SET action_id=' '",
        "DELETE FROM {targets}",
        "DELETE FROM {effects}",
    ],
)
def test_mismatched_state_or_receipt_is_not_repaired(trial, mutation):
    store, path, alter = trial
    _commit(store)
    alter(mutation)
    before = path.read_bytes()
    assert not store.sole_effects_ok(**KEY, entries=1)
    assert path.read_bytes() == before
