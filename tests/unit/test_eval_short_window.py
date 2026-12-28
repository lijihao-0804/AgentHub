"""Local callback/SQLite acceptance. Never contacts the provider."""

import asyncio
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from scripts import ctx43_gateway as gateway
from scripts.eval_cost_window import CostWindow, Tariff
from scripts.eval_short_window import SharedShortLedger, SharedShortTransport

PRICE = Tariff(gateway.MODEL, 2, 8, 50000000, 5000000, 1000, "a" * 64)


@pytest.fixture()
def pool(tmp_path):
    w = CostWindow(tmp_path / "shared.sqlite3", PRICE)
    w.initialize()
    return w


def lane(tmp_path, pool, tag="batch"):
    return SharedShortLedger(tmp_path / tag, window=pool, reservation_fen=12)


def reserve(ledger, key="synthetic"):
    ledger.reserve(key, input_bytes=30, max_tokens=160)


def settled(ledger):
    return ledger.settle("synthetic", input_tokens=27, output_tokens=5)


def test_no_reopen_without_original_shared_policy(pool, tmp_path):
    from scripts.eval4_gateway import EvaluationLedger

    with lane(tmp_path, pool):
        pass
    other = CostWindow(tmp_path / "unrelated.sqlite3", PRICE)
    other.initialize()
    with pytest.raises(RuntimeError, match="binding"), lane(tmp_path, other):
        pytest.fail()
    with EvaluationLedger(tmp_path / "batch", reservation_fen=12, short_context=True) as old:
        with pytest.raises(ValueError, match="window required"):
            reserve(old)
        assert old.occupied() == 0


def test_subprocess_exit_between_updates_does_not_free_slot(pool, tmp_path):
    root = Path(__file__).resolve().parents[2]
    script = """
import os,sys
sys.path.insert(0,sys.argv[1])
from pathlib import Path
from scripts.eval_short_window import SharedShortLedger,MODEL
from scripts.eval_cost_window import CostWindow,Tariff
path=Path(sys.argv[2])
win=CostWindow(path/'shared.sqlite3',Tariff(MODEL,2,8,50000000,5000000,1000,'a'*64))
with SharedShortLedger(path/'batch',window=win,reservation_fen=12) as ledger:
    ledger.reserve("synthetic",input_bytes=30,max_tokens=160)
    db=ledger._connection()
    db.create_function("interrupt_here",0,lambda: os._exit(17))
    db.execute('''CREATE TEMP TRIGGER crash BEFORE UPDATE OF used ON cap.balance
    BEGIN SELECT interrupt_here(); END''')
    ledger.settle("synthetic",input_tokens=27,output_tokens=5)
"""
    result = subprocess.run(
        [sys.executable, "-IB", "-c", script, str(root), str(tmp_path)], check=False, timeout=40
    )
    assert result.returncode == 17
    assert pool.audit().unknown == 17664
    with pytest.raises(ValueError, match="Unconfirmed"), lane(tmp_path, pool):
        pytest.fail()
    with closing(sqlite3.connect(tmp_path / "batch" / "eval4.sqlite3")) as db:
        assert db.execute("SELECT status FROM attempts").fetchone() == ("RESERVED_OR_UNKNOWN",)


def test_commit_close_reopen_and_never_reuse(pool, tmp_path):
    with lane(tmp_path, pool) as account:
        reserve(account)
        assert pool.audit().unknown == 17664
        assert settled(account) == "0.000094"
        assert pool.audit().metered == 94
        with pytest.raises(ValueError):
            settled(account)
    with lane(tmp_path, pool) as recovered:
        assert recovered.occupied() == 1
        with pytest.raises(ValueError):
            reserve(recovered)
    with lane(tmp_path, pool, "other") as other:
        with pytest.raises(sqlite3.IntegrityError):
            reserve(other)
        assert other.occupied() == 0
    assert pool.audit().completed_calls == 1


@pytest.mark.parametrize("event", ["crash", "stop", "too_big", "fault", "changed", "cached"])
def test_no_partial_refund_after_stop_or_failed_settlement(tmp_path, pool, event):
    with lane(tmp_path, pool) as a:
        reserve(a)
        if event == "stop":
            a.stop_short()
        if event == "too_big":
            with pytest.raises(ValueError):
                a.settle("synthetic", input_tokens=1, output_tokens=161)
        if event == "fault":
            a._connection().execute("""CREATE TEMP TRIGGER bad BEFORE UPDATE OF state ON cap.calls
                BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
            with pytest.raises(sqlite3.IntegrityError):
                settled(a)
        if event == "changed":
            a._connection().execute("UPDATE cap.policy SET margin=margin-1")
            a._connection().commit()
            with pytest.raises(RuntimeError):
                settled(a)
            a._connection().execute("UPDATE cap.policy SET margin=margin+1")
            a._connection().commit()
        if event == "cached":
            a._connection().execute("PRAGMA cap.synchronous=OFF")
            with pytest.raises(RuntimeError):
                settled(a)
    with closing(sqlite3.connect(tmp_path / "batch" / "eval4.sqlite3")) as db:
        assert db.execute("SELECT status,input_tokens,cost_cny FROM attempts").fetchall() == [
            ("RESERVED_OR_UNKNOWN", None, None)
        ]
    with pytest.raises(ValueError), lane(tmp_path, pool):
        pytest.fail("unknown cannot be re-opened")
    with lane(tmp_path, pool, "new") as b:
        with pytest.raises(ValueError):
            settled(b)
    assert pool.audit().unknown == 17664 and pool.audit().metered == 0


def test_one_stop_across_threads_and_standard_admission(pool, tmp_path):
    def worker(i):
        with lane(tmp_path, pool, f"batch{i}") as batch:
            try:
                reserve(batch, f"request{i}")
            except RuntimeError as error:
                assert "block dispatch" in str(error)
                assert batch.occupied() == 0
                return False
            return True

    with ThreadPoolExecutor(max_workers=6) as workers:
        assert sum(workers.map(worker, range(9))) == 3
    assert pool.audit().unknown == 3 * 17664
    restarted = CostWindow(tmp_path / "shared.sqlite3", PRICE)
    with pytest.raises(RuntimeError, match="block dispatch"):
        restarted.reserve("fresh", model=gateway.MODEL, input_limit=4, output_limit=5)


@pytest.mark.parametrize(
    "alter", [dict(model="wrong"), dict(input_rate=1), dict(output_rate=9), dict(total=50_000_001)]
)
def test_missing_or_unpriced_policy_rejected(tmp_path, alter):
    wrong = CostWindow(tmp_path / "not_here", replace(PRICE, **alter))
    with pytest.raises(ValueError):
        lane(tmp_path, wrong)
    assert not (tmp_path / "not_here").exists()


def test_incompatible_journal_or_budget_cannot_admit(pool, tmp_path):
    with closing(sqlite3.connect(tmp_path / "shared.sqlite3")) as c:
        c.execute("PRAGMA journal_mode=WAL")
    with pytest.raises(RuntimeError, match="rollback"), lane(tmp_path, pool):
        pytest.fail()
    small = CostWindow(tmp_path / "tiny.sqlite3", replace(PRICE, total=1100, margin=0))
    small.initialize()
    with lane(tmp_path, small, "bad") as b:
        with pytest.raises(RuntimeError):
            reserve(b)
        assert b.occupied() == 0


@pytest.mark.parametrize(
    "event", ["ok", "timeout", "usage", "length", "cancel", "empty", "mismatch", "partial"]
)
def test_stream_binding(monkeypatch, tmp_path, pool, event):
    calls = []

    async def send(*args):
        calls.append(True)
        assert pool.audit().unknown == 17664
        text = "" if event == "empty" else "[]"
        yield NS(message_delta=text, response=None)
        if event == "timeout":
            raise TimeoutError
        if event == "cancel":
            raise asyncio.CancelledError
        if event == "partial":
            return
        yield NS(
            message_delta=None,
            response=NS(
                content="{}" if event == "mismatch" else text,
                tool_calls=(),
                finish_reason="length" if event == "length" else "stop",
                usage=None
                if event == "usage"
                else NS(input_tokens=27, output_tokens=5, cached_tokens=0),
            ),
        )

    monkeypatch.setattr(gateway, "build_gateway", lambda *args, **kw: (NS(stream=send), None))

    async def go():
        async with SharedShortTransport(
            "ws-example.cn-beijing.maas.aliyuncs.com",
            "fixture",
            tmp_path / "new",
            window=pool,
            reservation_fen=8,
        ) as gw:
            gw.accept_metered_limits()

            async def ask():
                return await gw.request(
                    "synthetic", [{"role": "user", "content": "ok"}], window=8192, reserve=160
                )

            if event in ("ok", "length"):
                result, metrics = await ask()
                assert result == ("[]" if event == "ok" else "")
                assert metrics["output_tokens"] == 5 and pool.audit().metered == 94
                assert pool.audit().unknown == 0
            else:
                with pytest.raises((gateway.MeteringFailure, asyncio.CancelledError)):
                    await ask()
                with pytest.raises(gateway.MeteringFailure):
                    await ask()
                assert pool.audit().unknown == 17664

    asyncio.run(go())
    assert len(calls) == 1
