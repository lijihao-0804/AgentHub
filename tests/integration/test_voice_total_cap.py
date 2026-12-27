"""Run serially against an isolated migrated PostgreSQL DB with no other writers."""

import asyncio
from datetime import timedelta
from decimal import Decimal as D
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from packages.core.errors.exceptions import AgentHubError
from packages.voice import ledger as accounting
from packages.voice.ledger import VoiceLedger
from packages.voice.models import VoiceDailyTotal, VoiceTurn
from tests.integration.test_thread_history_m3 import TEST_DATABASE_URL, db_factory
from tests.integration.test_voice_ledger import _account, _reject

__all__ = ["db_factory"]
pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
postgres = pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required")
LIMIT = "VOICE_BUDGET_EXCEEDED"


@pytest.mark.parametrize("bad", [D(0), D(-1), D("NaN"), D("Infinity"), D("1.00000000001"), 1.0])
async def test_invalid_total_rejected_before_opening_database(bad):
    await _reject(
        VoiceLedger(None).reserve(
            workspace_id=uuid4(),
            subject_id=uuid4(),
            conversation_id=uuid4(),
            thread_id=uuid4(),
            agent_version_id=uuid4(),
            request_key=uuid4().hex,
            profile_hash="a" * 64,
            cap_cny=D("10"),
            subject_cap_cny=D("1"),
            reserve_cny=D(".5"),
            lifetime_cap_cny=bad,
        ),
        "VALIDATION_ERROR",
    )


async def _spent(factory):
    async with factory() as session:
        return await session.scalar(select(func.sum(VoiceDailyTotal.charged_cny))) or D(0)


async def _previous_day(factory, turn_id, *, expired=False):
    # Shift only the synthetic charge; leave any preexisting day balances intact.
    async with factory.begin() as session:
        turn = await session.get(VoiceTurn, turn_id)
        today = await session.get(VoiceDailyTotal, turn.budget_day)
        turn.budget_day -= timedelta(days=1)
        prior = await session.get(VoiceDailyTotal, turn.budget_day)
        if prior is None:
            prior = VoiceDailyTotal(budget_day=turn.budget_day, charged_cny=D(0))
            session.add(prior)
        today.charged_cny -= turn.charged_cny
        prior.charged_cny += turn.charged_cny
        if expired:
            turn.created_at -= timedelta(days=1)
            turn.expires_at -= timedelta(days=1)


@postgres
async def test_old_uncapped_charge_and_concurrent_workspaces_share_one_limit(db_factory):
    before = await _spent(db_factory)
    args, _, _ = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    old = await ledger.reserve(**args)  # Pre-opt-in history still counts.
    await _previous_day(db_factory, old)
    await ledger.finish(old, status="SUCCEEDED", metrics={}, estimated_cny=D(".4"))
    a, _, _ = await _account(db_factory)
    b, _, _ = await _account(db_factory)
    cap = before + D(".9")
    result = await asyncio.gather(
        *(VoiceLedger(db_factory).reserve(**r, lifetime_cap_cny=cap) for r in (a, b)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, UUID) for r in result) == 1
    assert [(r.code, r.status_code) for r in result if isinstance(r, AgentHubError)] == [
        (LIMIT, 429)
    ]
    assert await _spent(db_factory) == cap
    await _reject(ledger.reserve(**args, lifetime_cap_cny=cap), "VOICE_DUPLICATE")
    # Passing None explicitly retains daily-only admission for callers without the cap.
    loser = b if isinstance(result[0], UUID) else a
    assert await ledger.reserve(**loser, lifetime_cap_cny=None)
    assert await _spent(db_factory) == cap + D(".5")


@postgres
async def test_expired_prior_day_stays_charged_after_denial_and_late_finish(db_factory):
    before = await _spent(db_factory)
    args, _, _ = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    cap = before + D(".5")
    old = await ledger.reserve(**args, lifetime_cap_cny=cap)
    await _previous_day(db_factory, old, expired=True)
    new = {**args, "request_key": uuid4().hex, "lifetime_cap_cny": cap}
    await _reject(ledger.reserve(**new), LIMIT)
    async with db_factory() as session:
        assert (await session.get(VoiceTurn, old)).status == "UNKNOWN_OUTCOME"
    assert await ledger.abort_setup(old) == "UNKNOWN_OUTCOME"
    assert (
        await ledger.finish(old, status="SUCCEEDED", estimated_cny=D(0), metrics={})
        == "UNKNOWN_OUTCOME"
    )
    await _reject(ledger.reserve(**args, lifetime_cap_cny=cap), "VOICE_DUPLICATE")
    await _reject(ledger.reserve(**new), LIMIT)
    assert await _spent(db_factory) == cap


@postgres
@pytest.mark.parametrize("unpriced", [False, True])
async def test_expired_hold_accepts_one_late_receipt_on_its_original_day(db_factory, unpriced):
    args, _, _ = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    before = await _spent(db_factory)
    old = await ledger.reserve(**args)
    await _previous_day(db_factory, old, expired=True)
    # Even a rejected duplicate commits the expiration before finish acquires its locks.
    await _reject(ledger.reserve(**args), "VOICE_DUPLICATE")
    async with db_factory() as session:
        row = await session.get(VoiceTurn, old)
        assert row.status == "UNKNOWN_OUTCOME" and row.metrics == {}
        finished, day = row.finished_at, row.budget_day
        previous = (await session.get(VoiceDailyTotal, day)).charged_cny

    amount = D(".70033")
    metrics = {"usage_complete": not unpriced, "unpriced_usage": unpriced}
    replies = await asyncio.gather(
        *(
            ledger.finish(old, status="SUCCEEDED", metrics=metrics, estimated_cny=amount)
            for _ in range(3)
        )
    )
    assert replies == ["UNKNOWN_OUTCOME"] * 3
    assert await ledger.abort_setup(old) == "UNKNOWN_OUTCOME"
    assert await _spent(db_factory) == before + amount
    async with db_factory() as session:
        row = await session.get(VoiceTurn, old)
        assert row.finished_at == finished and row.status == "UNKNOWN_OUTCOME"
        assert row.charged_cny == row.estimated_cny == amount
        assert row.metrics["unpriced_usage"] is unpriced
        assert (await session.get(VoiceDailyTotal, day)).charged_cny == previous + amount - D(".5")
    await _reject(ledger.reserve(**args), "VOICE_DUPLICATE")
    next_turn = ledger.reserve(**{**args, "request_key": uuid4().hex})
    if unpriced:
        await _reject(next_turn, "VOICE_LEDGER_UNAVAILABLE")
    else:
        assert await ledger.abort_setup(await next_turn) == "CANCELLED"
    assert await _spent(db_factory) == before + amount


@postgres
async def test_partial_settlement_and_setup_release_only_once(db_factory):
    before = await _spent(db_factory)
    args, _, _ = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    cap = before + D(".65")
    old = await ledger.reserve(**args, lifetime_cap_cny=cap)
    await _previous_day(db_factory, old)
    results = await asyncio.gather(
        *(
            ledger.finish(old, status="SUCCEEDED", metrics={}, estimated_cny=D(".15"))
            for _ in range(4)
        )
    )
    assert results == ["SUCCEEDED"] * 4
    assert await ledger.abort_setup(old) == "SUCCEEDED"
    assert await _spent(db_factory) == before + D(".15")
    new = {**args, "request_key": uuid4().hex}
    await _reject(ledger.reserve(**new, lifetime_cap_cny=cap - D("1e-10")), LIMIT)
    turn = await ledger.reserve(**new, lifetime_cap_cny=cap)
    assert await _spent(db_factory) == cap
    assert await asyncio.gather(*(ledger.abort_setup(turn) for _ in range(4))) == ["CANCELLED"] * 4
    await _reject(ledger.reserve(**new, lifetime_cap_cny=cap), "VOICE_DUPLICATE")
    assert await _spent(db_factory) == before + D(".15")


@postgres
async def test_admission_waits_for_previous_day_settlement(db_factory, monkeypatch):
    # Pause a prior-day settlement under its real locks. The incoming reservation
    # fits the stale balance, but not the final one. Do not rely on sleep timing.
    before = await _spent(db_factory)
    ledger = VoiceLedger(db_factory)
    args, _, _ = await _account(db_factory)
    candidate, _, _ = await _account(db_factory)
    cap = before + D("1")
    old = await ledger.reserve(**args, lifetime_cap_cny=cap)
    await _previous_day(db_factory, old)
    lock_day = accounting._lock_day
    held, incoming, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    pids = []

    async def gate(session, day):
        pids.append(await session.scalar(select(func.pg_backend_pid())))
        if len(pids) == 1:
            total = await lock_day(session, day)
            held.set()
            await release.wait()
            return total
        incoming.set()
        return await lock_day(session, day)

    monkeypatch.setattr(accounting, "_lock_day", gate)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        tasks.create_task(ledger.finish(old, status="SUCCEEDED", metrics={}, estimated_cny=D(".7")))
        await held.wait()
        admission = tasks.create_task(
            _reject(ledger.reserve(**candidate, lifetime_cap_cny=cap), LIMIT)
        )
        await incoming.wait()
        async with db_factory() as observer:
            while pids[0] not in await observer.scalar(select(func.pg_blocking_pids(pids[1]))):
                assert not admission.done()
                await asyncio.sleep(0.01)
        release.set()
    assert await _spent(db_factory) == before + D(".7")
