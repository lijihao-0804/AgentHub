"""Synthetic ledgers only. No provider, configuration or external receipts."""

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier

import pytest

from scripts.eval4_gateway import ShortStop
from scripts.eval_cost_window import CostWindow, Tariff
from scripts.eval_short_window import MODEL, SharedShortLedger

RATE = Tariff(MODEL, 2, 8, 200_000, 10_000, 1_000, "c" * 64)
BOUND = RATE.charge(8192, 160)


@pytest.fixture
def pool(tmp_path):
    w = CostWindow(tmp_path / "cap.sqlite3", RATE)
    w.initialize()
    return w


def lane(w, name="lane", ceiling=2):
    return SharedShortLedger(w._path.parent / name, window=w, reservation_fen=ceiling)


def reserve(account, slot="example"):
    account.reserve(slot, input_bytes=44, max_tokens=160)


def standard(w, slot="standard"):
    w.reserve(slot, model=MODEL, input_limit=8192, output_limit=160)


def settle(account, slot="example"):
    return account.settle(slot, input_tokens=27, output_tokens=5)


def copy_db(src, dst):
    with closing(sqlite3.connect(src)) as source, closing(sqlite3.connect(dst)) as target:
        source.backup(target)


def rejected_everywhere(w):
    with pytest.raises(RuntimeError):
        w.audit()
    with pytest.raises(RuntimeError):
        standard(w)
    with pytest.raises(RuntimeError), lane(w, "other"):
        pytest.fail("unreconciled window admitted a new ledger")


@pytest.mark.parametrize("completed", [False, True])
def test_restored_bound_empty_lane_does_not_reset_local_capacity(pool, tmp_path, completed):
    local = tmp_path / "lane" / "eval4.sqlite3"
    saved = tmp_path / "snapshot"
    with lane(pool) as a:
        copy_db(local, saved)
        reserve(a)
        if completed:
            settle(a)
    copy_db(saved, local)
    with pytest.raises(RuntimeError), lane(pool) as reopened:
        reserve(reopened, "fresh")
    rejected_everywhere(pool)
    assert not (tmp_path / "other" / "eval4.sqlite3").exists()


def test_reverting_cap_to_before_first_lane_blocks_cross_lane_reuse(pool, tmp_path):
    saved = tmp_path / "snapshot"
    copy_db(pool._path, saved)
    with lane(pool) as a:
        reserve(a)
    assert pool.audit().unknown == BOUND
    copy_db(saved, pool._path)
    restored = CostWindow(pool._path, RATE)
    with pytest.raises(RuntimeError), lane(restored, "other") as b:
        reserve(b)
    rejected_everywhere(restored)


def test_inconsistent_counter_disallows_settlement_and_both_reservation_types(tmp_path):
    rate = replace(RATE, total=RATE.margin + RATE.opening + 2 * BOUND)
    pool = CostWindow(tmp_path / "budget", rate)
    pool.initialize()
    with lane(pool, ceiling=6) as a:
        reserve(a)
        reserve(a, "second")
        db = a._connection()
        with db:
            db.execute("UPDATE cap.balance SET used=?", (BOUND,))
        with pytest.raises(RuntimeError):
            settle(a)
        with pytest.raises(RuntimeError):
            reserve(a, "third")
        assert db.execute("SELECT DISTINCT status FROM attempts").fetchall() == [
            ("RESERVED_OR_UNKNOWN",)
        ]
        assert db.execute(
            "SELECT sum(max_cost) FROM cap.calls WHERE state='UNKNOWN'"
        ).fetchone() == (2 * BOUND,)
    rejected_everywhere(pool)


def test_mixed_restart_shares_one_unresolved_limit(pool):
    with lane(pool, ceiling=4) as a:
        reserve(a)
        reserve(a, "second")
    standard(pool)
    reopened = CostWindow(pool._path, RATE)
    with lane(reopened, "other") as b, pytest.raises(RuntimeError, match="block dispatch"):
        reserve(b, "fourth")
    with pytest.raises(RuntimeError, match="block dispatch"):
        standard(reopened, "fourth")
    reopened.mark_unknown("standard")
    assert reopened.audit().unknown == 3 * BOUND


def test_legacy_window_is_never_silently_bootstrapped(tmp_path):
    path = tmp_path / "legacy"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE policy(model,ir,orr,total,margin,opening,evidence);
            CREATE TABLE balance(used,n);
            INSERT INTO balance VALUES(0,0);
            CREATE TABLE calls(id,state,max_in,max_out,max_cost,input,output,charge);
        """)
        db.execute(
            "INSERT INTO policy VALUES(?,?,?,?,?,?,?)", (MODEL, 2, 8, 200000, 10000, 1000, "c" * 64)
        )
    old_hash = hashlib.sha256(path.read_bytes()).digest()
    rejected_everywhere(CostWindow(path, RATE))
    assert hashlib.sha256(path.read_bytes()).digest() == old_hash
    assert list(tmp_path.iterdir()) == [path]


def test_unbound_local_ledger_cannot_be_adopted_or_modified(pool, tmp_path):
    local = tmp_path / "lane" / "eval4.sqlite3"
    local.parent.mkdir()
    with closing(sqlite3.connect(local)) as db, db:
        db.execute("CREATE TABLE unrelated(id INTEGER)")
    previous = local.read_bytes()
    with pytest.raises(RuntimeError, match="binding"), lane(pool):
        pytest.fail("legacy file was opened for a new short run")
    assert local.read_bytes() == previous
    assert pool.audit().available == RATE.total - RATE.margin - RATE.opening


@pytest.mark.parametrize("missing", ["lane", "window", "guard"])
def test_reopen_never_replaces_missing_bundle_files(pool, tmp_path, missing):
    with lane(pool) as a:
        reserve(a)
    path = {
        "lane": tmp_path / "lane" / "eval4.sqlite3",
        "window": pool._path,
        "guard": pool._guard,
    }[missing]
    path.rename(path.with_name("saved"))
    with pytest.raises((RuntimeError, sqlite3.OperationalError)):
        standard(pool)
    with pytest.raises((RuntimeError, sqlite3.OperationalError)), lane(pool):
        pytest.fail("replaced missing ledger")
    with pytest.raises(FileExistsError):
        pool.initialize()
    assert not path.exists()


@pytest.mark.parametrize("restored", ["window", "guard"])
def test_stale_standard_window_or_witness_cannot_recredit(pool, tmp_path, restored):
    path = pool._path if restored == "window" else pool._guard
    old = tmp_path / "original"
    latest = tmp_path / "latest"
    copy_db(path, old)
    standard(pool)
    copy_db(path, latest)
    copy_db(old, path)
    rejected_everywhere(pool)
    with pytest.raises(RuntimeError):
        settle(pool, "standard")
    with pytest.raises(RuntimeError):
        pool.mark_unknown("standard")
    copy_db(latest, path)
    assert pool.audit().pending == BOUND
    assert settle(pool, "standard") == 94


def test_rolling_back_stop_only_blocks_the_whole_window(pool, tmp_path):
    local = tmp_path / "lane" / "eval4.sqlite3"
    old = tmp_path / "before_stop"
    with lane(pool) as a:
        copy_db(local, old)
        a.stop_short()
        a.stop_short()
    assert pool.audit().unknown_calls == 0
    with pytest.raises(ValueError), lane(pool):
        pytest.fail("stopped lane reopened")
    copy_db(old, local)
    rejected_everywhere(pool)


def test_live_lane_and_standard_settlement_both_recheck_different_peer(pool, tmp_path):
    with lane(pool) as a:
        reserve(a)
        settle(a)
    standard(pool)
    with lane(pool, "second", ceiling=4) as b:
        reserve(b, "live")
        with closing(sqlite3.connect(tmp_path / "lane" / "eval4.sqlite3")) as db, db:
            # Same row count and same charge, different token split.
            db.execute("UPDATE attempts SET input_tokens=23, output_tokens=6")
        with pytest.raises(RuntimeError):
            settle(b, "live")
        with pytest.raises(RuntimeError):
            reserve(b, "fresh")
        with pytest.raises(RuntimeError):
            settle(pool, "standard")
        assert b.occupied() == 1
    rejected_everywhere(pool)


@pytest.mark.parametrize("action", ["reserve", "settle"])
def test_witness_write_failure_rolls_back_the_entire_transaction(pool, action):
    with lane(pool) as a:
        if action == "settle":
            reserve(a)
        db = a._connection()
        db.execute("""CREATE TEMP TRIGGER reject_seal BEFORE UPDATE ON witness.seal
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="synthetic failure"):
            (settle if action == "settle" else reserve)(a)
        assert a.occupied() == int(action == "settle")
        if action == "settle":
            with pytest.raises(ValueError):
                settle(a)
    balance = pool.audit()
    assert balance.metered == 0
    assert balance.unknown == (BOUND if action == "settle" else 0)


def test_mixed_concurrent_window_checks_reserve_exactly_three(pool):
    n = 8
    ready = Barrier(n)

    def worker(index):
        reopened = CostWindow(pool._path, RATE)
        slot = f"job-{index}"
        try:
            if index % 2:
                with lane(reopened, slot) as a:
                    ready.wait(timeout=20)
                    reserve(a, slot)
            else:
                ready.wait(timeout=20)
                standard(reopened, slot)
        except RuntimeError as error:
            assert "block dispatch" in str(error)
            return 0
        return 1

    with ThreadPoolExecutor(max_workers=n) as workers:
        assert sum(workers.map(worker, range(n))) == 3
    b = pool.audit()
    assert b.pending_calls + b.unknown_calls == 3
    assert b.unknown + b.pending == 3 * BOUND


def test_full_cost_settlement_still_requires_a_real_state_change(pool):
    standard(pool)
    with closing(sqlite3.connect(pool._path)) as db:
        db.execute("""CREATE TRIGGER skip_state BEFORE UPDATE OF state ON calls
            BEGIN SELECT RAISE(IGNORE); END""")
    with pytest.raises(RuntimeError):
        pool.settle("standard", input_tokens=8192, output_tokens=160)
    b = pool.audit()
    assert b.pending == BOUND and b.completed_calls == 0


def test_post_write_witness_drift_does_not_commit_a_new_short_call(pool):
    with lane(pool) as a:
        db = a._connection()
        db.execute("""CREATE TEMP TRIGGER undo_stamp AFTER UPDATE ON witness.seal
            BEGIN UPDATE seal SET checksum=OLD.checksum; END""")
        with pytest.raises(RuntimeError):
            reserve(a)
        assert a.occupied() == 0
    assert pool.audit().unknown_calls == 0


@pytest.mark.parametrize("bad_diagnostics", [False, True])
def test_durable_stop_keeps_only_inflight_settlement(pool, bad_diagnostics):
    with lane(pool, ceiling=6) as a:
        reserve(a)
        reserve(a, "incomplete")
        db = a._connection()
        if bad_diagnostics:
            db.execute("CREATE TABLE short_stop(broken)")
        a.stop_short(ShortStop.MISSING_USAGE, "not a diagnostic code")
        a.stop_short(ShortStop.OTHER)
        if not bad_diagnostics:
            assert db.execute("SELECT reason,gateway_code FROM short_stop").fetchall() == [
                ("missing_usage", None)
            ]
        assert settle(a) == "0.000094"
        with pytest.raises(ValueError):
            reserve(a, "another")
    b = pool.audit()
    assert (b.metered, b.unknown) == (94, BOUND)
    with pytest.raises(ValueError), lane(pool, ceiling=6):
        pytest.fail("stopped lane cannot start again")


def test_witness_binds_request_identity_even_when_balance_is_unchanged(pool):
    standard(pool)
    with closing(sqlite3.connect(pool._path)) as db, db:
        db.execute("UPDATE calls SET id=?", ("d" * 64,))
    rejected_everywhere(pool)


def test_more_registered_peers_than_sqlite_attachment_limit(pool):
    for n in range(12):
        with lane(pool, f"peer{n}") as a:
            slot = f"example{n}"
            reserve(a, slot)
            assert settle(a, slot) == "0.000094"
    assert pool.audit().metered == 12 * 94
    standard(pool)
    assert settle(pool, "standard") == 94
