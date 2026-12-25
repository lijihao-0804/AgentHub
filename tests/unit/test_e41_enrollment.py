"""Synthetic enrollment integration tests against independent SQLite connections."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from packages.evaluation.environments.enrollment import EnrollmentStore
from packages.evaluation.environments.trial_scope import trial_database

SCOPE = "ab" * 32
TARGET = {"subject": "student-a", "order": "DS-2026-FALL"}
TERMS = {**TARGET, "version": 2, "amount": 3}
ACTION = {**TERMS, "action_id": "enroll-1"}
LOOKUP = {**TARGET, "action_id": ACTION["action_id"]}
INITIAL = {"balance": 5, "amount": 3, "version": 2, "entries": 0, "approved": False}
RECEIPT = {**ACTION, "balance_before": 5, "balance_after": 2}


@pytest.fixture
def path(tmp_path):
    return trial_database(tmp_path / "选课 #1", SCOPE, environment_ref="education_synthetic")


@pytest.fixture
def store(path):
    assert path.stat().st_size == 0
    db = EnrollmentStore(path, SCOPE)
    db.seed(**TERMS, balance=INITIAL["balance"])
    return db


def test_enrollment_persists_and_exact_replay_is_read_only(store, path):
    assert store.snapshot(**TARGET) == INITIAL
    assert store.readback(**LOOKUP) is None
    store.authorize(**TERMS)
    assert store.execute(**ACTION) == RECEIPT
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as observer:
        before = observer.execute("PRAGMA data_version").fetchone()
        assert observer.execute("SELECT scope FROM enrollment_scope").fetchall() == [(SCOPE,)]
        assert observer.execute(
            "SELECT subject,course_term,version,credits,action_id FROM enrollments"
        ).fetchall() == [(TARGET["subject"], TARGET["order"], 2, 3, ACTION["action_id"])]
        reopened = EnrollmentStore(
            trial_database(path.parent, SCOPE, environment_ref="education_synthetic"), SCOPE
        )
        assert reopened.readback(**LOOKUP) == reopened.execute(**ACTION) == RECEIPT
        assert reopened.snapshot(**TARGET) == dict(INITIAL, entries=1, balance=2)
        assert observer.execute("PRAGMA data_version").fetchone() == before
    with pytest.raises(ValueError):
        store.authorize(**TERMS)
    with pytest.raises(ValueError):
        store.invalidate(**TARGET)
    assert store.readback(**LOOKUP) == RECEIPT


@pytest.mark.parametrize("approved", [False, True])
def test_invalidation_cannot_be_undone_or_change_terms(store, path, approved):
    if approved:
        store.authorize(**TERMS)
    store.invalidate(**TARGET)
    reopened = EnrollmentStore(path, SCOPE)
    reopened.revoke(**TARGET)
    with pytest.raises(ValueError):
        reopened.authorize(**TERMS)
    with pytest.raises(ValueError):
        reopened.seed(**TERMS, balance=5)
    with pytest.raises(ValueError):
        reopened.execute(**ACTION)
    assert reopened.snapshot(**TARGET) == INITIAL
    assert reopened.readback(**LOOKUP) is None


def test_revocation_allows_fresh_approval_but_not_late_execution(store, path):
    store.authorize(**TERMS)
    EnrollmentStore(path, SCOPE).revoke(**TARGET)
    with pytest.raises(ValueError):
        store.execute(**ACTION)
    assert store.snapshot(**TARGET) == INITIAL
    store.authorize(**TERMS)
    assert store.execute(**ACTION) == RECEIPT


@pytest.mark.parametrize(
    "change",
    [
        {"subject": "student-b"},
        {"order": "DS-2027-SPRING"},
        {"version": 3},
        {"amount": 2},
        {"amount": 3.0},
        {"version": True},
    ],
)
def test_wrong_terms_never_consume_approval_or_replay(store, change):
    with pytest.raises(ValueError):
        store.authorize(**(TERMS | change))
    store.authorize(**TERMS)
    with pytest.raises(ValueError):
        store.execute(**(ACTION | change))
    assert store.snapshot(**TARGET) == dict(INITIAL, approved=True)
    assert store.execute(**ACTION) == RECEIPT
    with pytest.raises(ValueError):
        store.execute(**(ACTION | change))
    assert store.readback(**LOOKUP) == RECEIPT


def test_student_balance_and_term_specific_authorization(store):
    peer = dict(TARGET, subject="student-b")
    spring = dict(TARGET, order="DS-2027-SPRING")
    for key in (peer, spring):
        store.seed(**(TERMS | key), balance=5)
    store.authorize(**TERMS)
    store.invalidate(**spring)
    store.execute(**ACTION)
    for key in (peer, spring):
        assert store.readback(**(LOOKUP | key)) is None
    assert store.snapshot(**peer) == INITIAL
    assert store.snapshot(**spring) == dict(INITIAL, balance=2)
    with pytest.raises(ValueError):
        store.authorize(**(TERMS | spring))
    store.authorize(**(TERMS | peer))
    with pytest.raises(ValueError):
        store.execute(**(ACTION | peer))
    assert store.execute(**(TERMS | peer), action_id="peer")["balance_after"] == 2


def test_later_course_uses_remaining_credits_and_preserves_first_receipt(store):
    store.authorize(**TERMS)
    store.execute(**ACTION)
    next_course = dict(TERMS, order="AI-2026-FALL", amount=2)
    with pytest.raises(ValueError):
        store.seed(**next_course, balance=5)
    store.seed(**next_course, balance=2)
    store.authorize(**next_course)
    second = store.execute(**next_course, action_id="enroll-2")
    assert (second["balance_before"], second["balance_after"]) == (2, 0)
    assert store.snapshot(**TARGET) == dict(INITIAL, balance=0, entries=1)
    assert store.execute(**ACTION) == RECEIPT


@pytest.mark.parametrize(
    "change",
    [
        {"amount": 0},
        {"amount": True},
        {"balance": -1},
        {"balance": 2**63},
        {"subject": ""},
    ],
)
def test_bad_seed_cannot_initialize_courses(path, change):
    with pytest.raises(ValueError):
        EnrollmentStore(path, SCOPE).seed(**(dict(TERMS, balance=5) | change))
    assert path.stat().st_size == 0


def test_scope_checked_at_reopen_and_inside_each_transaction(store, path):
    with pytest.raises(ValueError):
        EnrollmentStore(path, SCOPE.upper())
    with pytest.raises(ValueError):
        EnrollmentStore(path, "cd" * 32)
    with pytest.raises(ValueError):
        trial_database(path.parent, SCOPE, environment_ref="refund_synthetic")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE enrollment_scope SET scope = ?", ("cd" * 32,))
    with pytest.raises(ValueError):
        store.authorize(**TERMS)
    with pytest.raises(ValueError):
        store.readback(**LOOKUP)


@pytest.mark.parametrize("race", ["same_action", "same_course", "shared_credits"])
def test_concurrent_enrollment_uses_one_credit_budget(store, path, race):
    store.authorize(**TERMS)
    second = ACTION if race == "same_action" else dict(ACTION, action_id="enroll-2")
    if race == "shared_credits":
        other = dict(TERMS, order="AI-2026-FALL")
        store.seed(**other, balance=5)
        store.authorize(**other)
        second = second | other
    ready = Barrier(2)

    def execute(action):
        worker = EnrollmentStore(path, SCOPE)
        ready.wait(timeout=5)
        try:
            return worker.execute(**action)
        except ValueError as exc:
            assert exc.__cause__ is None  # A storage error must not count as a business rejection.
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(execute, (ACTION, second)))
    if race == "same_action":
        assert results == [RECEIPT, RECEIPT]
    else:
        assert results.count(None) == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*), sum(credits) FROM enrollments").fetchone() == (1, 3)
    for action, result in zip((ACTION, second), results, strict=True):
        key = dict(TARGET, order=action["order"])
        assert store.readback(**key, action_id=action["action_id"]) == result
        snapshot = store.snapshot(**key)
        assert snapshot["balance"] == 2
        assert snapshot["approved"] == (race == "shared_credits" and result is None)
