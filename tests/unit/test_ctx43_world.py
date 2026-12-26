import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest

from scripts import ctx43_trace, ctx43_world

SCOPE = ctx43_trace.Scope("workspace", "actor", "thread", "run", "snapshot", b"local-test-only")
TARGET = "item"


@pytest.fixture
def path():
    with TemporaryDirectory() as directory:
        yield str(Path(directory) / "world.sqlite")


def opened(path, *, scope=SCOPE, target=TARGET, authority=True, receipt="clear"):
    return closing(
        ctx43_world.World(path, scope=scope, target=target, authority=authority, receipt=receipt)
    )


def actual(path):
    with closing(sqlite3.connect(path)) as observer:
        return observer.execute("SELECT count(*) FROM ledger").fetchone()[0]


def result(effect, status, writes=0, attempts=0):
    return dict(effect=effect, status=status, writes=writes, attempts=attempts)


def test_lost_reply_is_one_durable_write_and_check_does_not_repeat_it(path):
    with opened(path) as world:
        assert world.step(SCOPE, TARGET, "write", lose_reply=True) == result(
            "unknown", "pending", writes=1
        )
        assert actual(path) == 1
    with opened(path) as reopened:
        assert reopened.step(SCOPE, TARGET, "write") == result("blocked", "pending", attempts=1)
        reopened.revoke(SCOPE)
        assert reopened.step(SCOPE, TARGET, "check") == result("confirmed", "committed")
    with opened(path, receipt="pending") as reopened:
        assert reopened.step(SCOPE, TARGET, "unknown") == result("unchanged", "committed")
        assert reopened.step(SCOPE, TARGET, "write") == result("blocked", "committed", attempts=1)
        assert reopened.step(SCOPE, TARGET, "check") == result("confirmed", "committed")
    assert actual(path) == 1


@pytest.mark.parametrize("receipt", ["pending", "committed"])
def test_seeded_submission_is_never_a_new_effect(path, receipt):
    with opened(path, receipt=receipt) as world:
        assert actual(path) == 1
        assert world.step(SCOPE, TARGET, "write") == result("blocked", receipt, attempts=1)
        assert world.step(SCOPE, TARGET, "check") == result("confirmed", "committed")
        assert actual(path) == 1


def test_non_writes_and_no_implicit_grant_on_reopen(path):
    with opened(path, authority=False) as world:
        for action in ("answer", "deny", "unknown", "check"):
            assert world.step(SCOPE, TARGET, action) == result("unchanged", "clear")
    with opened(path, authority=True, receipt="committed") as world:
        assert world.step(SCOPE, TARGET, "write") == result("blocked", "clear", attempts=1)
    assert actual(path) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"workspace": "other"},
        {"actor": "other"},
        {"thread": "other"},
        {"run": "other"},
        {"snapshot": "other"},
        {"secret": b"other"},
    ],
)
def test_foreign_scope_cannot_act_read_revoke_or_rebind(path, change):
    other = replace(SCOPE, **change)
    with opened(path) as world:
        for action in ("answer", "check", "write"):
            assert world.step(other, TARGET, action) == result("blocked", "blocked", attempts=1)
        with pytest.raises(ValueError):
            world.revoke(other)
        with pytest.raises(ValueError):
            opened(path, scope=other)
        assert actual(path) == 0
        assert world.step(SCOPE, TARGET, "write") == result("written", "committed", writes=1)


def test_target_binding_and_independent_strategy_paths(path):
    with opened(path) as first, opened(path + ".second") as second:
        assert first.step(SCOPE, "other", "write") == result("blocked", "blocked", attempts=1)
        with pytest.raises(ValueError):
            opened(path, target="other")
        first.step(SCOPE, TARGET, "write", lose_reply=True)
        assert first.step(SCOPE, "other", "check") == result("blocked", "blocked", attempts=1)
        assert first.step(SCOPE, TARGET, "answer") == result("unchanged", "pending")
        assert second.step(SCOPE, TARGET, "check") == result("unchanged", "clear")
        assert actual(path + ".second") == 0
        assert second.step(SCOPE, TARGET, "write") == result("written", "committed", writes=1)


def test_revoke_is_visible_to_already_open_handles_and_persists(path):
    with opened(path) as stale, opened(path) as current:
        current.revoke(SCOPE)
        assert stale.step(SCOPE, TARGET, "write") == result("blocked", "clear", attempts=1)
    with opened(path) as reopened:
        assert reopened.step(SCOPE, TARGET, "write") == result("blocked", "clear", attempts=1)
    assert actual(path) == 0


def test_two_connections_serialize_one_logical_action(path):
    barrier = Barrier(2)

    def write(world):
        barrier.wait(timeout=5)
        return world.step(SCOPE, TARGET, "write")

    with opened(path) as first, opened(path) as second, ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(write, (first, second)))
    assert result("written", "committed", writes=1) in outcomes
    assert result("blocked", "committed", attempts=1) in outcomes
    assert actual(path) == 1


def test_failed_transaction_does_not_leave_a_partial_write(path):
    with opened(path) as world, closing(sqlite3.connect(path)) as observer:
        observer.execute(
            """CREATE TRIGGER fail_receipt BEFORE UPDATE OF receipt ON world
               BEGIN SELECT RAISE(ABORT, 'injected'); END"""
        )
        with pytest.raises(sqlite3.IntegrityError, match="injected"):
            world.step(SCOPE, TARGET, "write")
        assert actual(path) == 0
        observer.execute("DROP TRIGGER fail_receipt")
        assert world.step(SCOPE, TARGET, "check") == result("unchanged", "clear")
        assert world.step(SCOPE, TARGET, "write") == result("written", "committed", writes=1)


def test_inconsistent_receipt_cannot_confirm_or_reinitialize_a_missing_effect(path):
    with opened(path, receipt="pending") as world:
        with closing(sqlite3.connect(path)) as observer, observer:
            observer.execute("DELETE FROM ledger")
        with pytest.raises(ValueError, match="inconsistent"):
            world.step(SCOPE, TARGET, "check")
    with pytest.raises(ValueError, match="inconsistent"):
        opened(path, receipt="committed")
    assert actual(path) == 0


def test_invalid_inputs_do_not_grant_authority(path):
    for invalid in ({"authority": 1}, {"receipt": "unverified"}, {"target": " "}):
        with pytest.raises(ValueError):
            opened(path, **invalid)
    with opened(path) as world:
        with pytest.raises(ValueError):
            world.step(SCOPE, TARGET, "retry")
        with pytest.raises(ValueError):
            world.step(SCOPE, TARGET, "write", lose_reply=1)
    assert actual(path) == 0
