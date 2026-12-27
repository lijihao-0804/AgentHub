"""Check deferred reads without relying on wall-clock sleep granularity."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from packages.agent_runtime import night_recovery
from tests.unit.test_adaptive_recovery import REF, Ledger, verify

pytestmark = pytest.mark.asyncio


def virtual_clock(monkeypatch):
    times = [0.0]

    @asynccontextmanager
    async def limit(deadline):
        assert deadline == 1
        yield

    async def wait(t):
        assert t >= 0
        times.append(times[-1] + t)

    fake = SimpleNamespace(
        sleep=wait,
        timeout_at=limit,
        get_running_loop=lambda: SimpleNamespace(time=lambda: times[-1]),
    )
    monkeypatch.setattr(night_recovery, "asyncio", fake)
    return times


async def read(reader, permit=lambda: True):
    return await verify(reader, permit, timeout_ms=1000, max_reads=3, schedule="paired")


@pytest.mark.parametrize("missing", ["missing", "busy"])
async def test_settle_reserves_consecutive_agreement(monkeypatch, missing):
    clock = virtual_clock(monkeypatch)
    calls = []
    result = await read(Ledger(missing, "ok", "ok"), lambda: calls.append(clock[-1]) is None)
    assert result.attempts == 3 and result.ticket_ref == REF
    assert calls == pytest.approx([0] * 2 + [0.55] * 4)


async def test_budget_reserves_two_complete_latest_observed_reads(monkeypatch):
    clock = virtual_clock(monkeypatch)
    starts = []

    class Slow(Ledger):
        async def query(self, **kw):
            starts.append(clock[-1])
            clock.append(clock[-1] + 0.27)
            return await super().query(**kw)

    result = await read(Slow("missing", "ok", "ok"))
    assert result.ticket_ref == REF
    assert starts == pytest.approx([0, 0.43, 0.70])


@pytest.mark.parametrize("at,attempts", [(0, 0), (0.3, 1)])
async def test_wait_invalidates_permission_before_further_reads(monkeypatch, at, attempts):
    clock = virtual_clock(monkeypatch)
    reader = Ledger("busy", "ok", "ok")
    result = await read(reader, lambda: clock[-1] < at)
    assert not result.evidence and result.reason == "denied"
    assert result.attempts == reader.calls == attempts


@pytest.mark.parametrize("tail", ["missing", "different", "busy", "negative", "wrong_key"])
async def test_no_wait_or_retry_after_first_success(monkeypatch, tail):
    clock = virtual_clock(monkeypatch)
    result = await read(Ledger("ok", tail, "ok"))
    assert result.ticket_ref is None and result.attempts == 2
    assert clock == [0]


async def test_unknown_or_cancelled_policy_never_holds_a_receipt(monkeypatch):
    reader = Ledger("ok", "ok")
    with pytest.raises(ValueError, match="schedule"):
        await verify(reader, schedule="blind")
    virtual_clock(monkeypatch)

    async def cancel(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(night_recovery.asyncio, "sleep", cancel)
    transient = Ledger("missing", "ok", "ok")
    with pytest.raises(asyncio.CancelledError):
        await read(transient)
    assert transient.calls == 1 and reader.calls == 0
