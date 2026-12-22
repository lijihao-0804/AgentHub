"""Run against an isolated, already migrated PostgreSQL database, without other writers."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.exc import SQLAlchemyError

from packages.core.errors.exceptions import AgentHubError
from packages.threads.coach_binding import CoachBindings
from packages.threads.coach_models import CoachBinding
from packages.voice.ledger import VoiceLedger
from packages.voice.models import VoiceDailyTotal, VoiceTurn
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_thread_history_m3 import TEST_DATABASE_URL, db_factory

__all__ = ["db_factory"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


async def _account(factory, subject=None):
    async with factory() as session:
        base = await _seed(session, label=uuid4().hex)
    key = dict(
        subject_id=subject or uuid4(), conversation_id=uuid4(), agent_id=base["version"].agent_id
    )
    thread = await CoachBindings(factory).reserve(base["context"], **key)
    return (
        dict(
            workspace_id=base["workspace_id"],
            subject_id=key["subject_id"],
            conversation_id=key["conversation_id"],
            thread_id=thread,
            agent_version_id=base["version"].id,
            request_key=uuid4().hex,
            profile_hash="a" * 64,
            cap_cny=D("999999"),
            subject_cap_cny=D("1"),
            reserve_cny=D("0.5"),
        ),
        base["context"],
        key,
    )


async def _total(factory):
    async with factory() as session:
        day = datetime.now(UTC).date()
        total = await session.get(VoiceDailyTotal, day)
        charged = await session.scalar(
            select(func.sum(VoiceTurn.charged_cny)).where(VoiceTurn.budget_day == day)
        )
        assert (total.charged_cny if total else 0) == (charged or 0)
        return charged or D(0)


async def _reject(awaitable, code):
    with pytest.raises(AgentHubError) as exc:
        await awaitable
    assert exc.value.code == code


async def test_competing_requests_and_settlements(db_factory):
    args, ctx, key = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    before = await _total(db_factory)
    results = await asyncio.gather(
        *(ledger.reserve(**args) for _ in range(8)), return_exceptions=True
    )
    [won] = [r for r in results if isinstance(r, UUID)]
    assert [r.code for r in results if isinstance(r, AgentHubError)] == ["VOICE_DUPLICATE"] * 7
    other = {**key, "conversation_id": uuid4()}
    thread = await CoachBindings(db_factory).reserve(ctx, **other)
    new = {
        **args,
        "conversation_id": other["conversation_id"],
        "thread_id": thread,
        "request_key": uuid4().hex,
    }
    await _reject(ledger.reserve(**new), "VOICE_BUSY")
    statuses = await asyncio.gather(
        *(
            ledger.finish(
                won,
                status="SUCCEEDED",
                estimated_cny=D("0.12345678901"),
                metrics={"usage_complete": True, "intent": "tech", "draft": "secret"},
            )
            for _ in range(6)
        )
    )
    assert statuses == ["SUCCEEDED"] * 6
    assert await _total(db_factory) == before + D("0.1234567891")
    async with db_factory() as session:
        row = await session.get(VoiceTurn, won)
        assert row.metrics == {"usage_complete": True, "intent": "tech"}
        assert args["request_key"] not in row.request_key_hash
    await _reject(ledger.reserve(**args), "VOICE_DUPLICATE")
    await _reject(ledger.reserve(**{**new, "subject_cap_cny": D(".62")}), "VOICE_BUDGET_EXCEEDED")
    assert await ledger.reserve(**new)


async def test_global_race_and_tenant_isolation(db_factory):
    a, ctx, key = await _account(db_factory)
    b, _, _ = await _account(db_factory, a["subject_id"])
    b["request_key"] = a["request_key"]
    ledger = VoiceLedger(db_factory)
    before = await _total(db_factory)
    for field in ("workspace_id", "thread_id", "conversation_id", "agent_version_id", "subject_id"):
        value = uuid4() if field == "subject_id" else b[field]
        await _reject(ledger.reserve(**{**a, field: value}), "THREAD_NOT_FOUND")
    results = await asyncio.gather(
        *(ledger.reserve(**{**args, "cap_cny": before + D(".5")}) for args in (a, b)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, UUID) for r in results) == 1
    assert [r.code for r in results if isinstance(r, AgentHubError)] == ["VOICE_BUDGET_EXCEEDED"]
    assert await _total(db_factory) == before + D(".5")
    assert await ledger.reserve(**(b if isinstance(results[0], UUID) else a))
    await CoachBindings(db_factory).revoke(ctx, **key)
    await _reject(ledger.reserve(**a), "THREAD_NOT_FOUND")


@pytest.mark.parametrize(
    "status,estimate,metrics",
    [
        ("CANCELLED", D(0), {}),
        ("CANCELLED", D(0), {"failure_code": "setup"}),
        ("FAILED", D(".1"), {}),
        ("UNKNOWN_OUTCOME", None, {}),
        ("SUCCEEDED", None, {}),
        ("SUCCEEDED", D(".1"), {"usage_complete": False}),
        ("SUCCEEDED", D(".1"), {"failure_code": "disconnect"}),
    ],
)
async def test_uncertain_never_refunds(db_factory, status, estimate, metrics):
    args, _, _ = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    before = await _total(db_factory)
    turn = await ledger.reserve(**args)
    assert (
        await ledger.finish(turn, status=status, metrics=metrics, estimated_cny=estimate) == status
    )
    assert await ledger.finish(turn, status="SUCCEEDED", metrics={}, estimated_cny=D(0)) == status
    assert await ledger.abort_setup(turn) == status
    assert await _total(db_factory) == before + D(".5")


@pytest.mark.parametrize("trigger", ["duplicate", "budget", "finish", "new"])
async def test_expired_reservation_cannot_be_refunded(db_factory, trigger):
    args, _, _ = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    before = await _total(db_factory)
    old = await ledger.reserve(**args)
    async with db_factory.begin() as session:
        await session.execute(
            update(VoiceTurn)
            .where(VoiceTurn.id == old)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
    if trigger == "duplicate":
        await _reject(ledger.reserve(**args), "VOICE_DUPLICATE")
    elif trigger == "budget":
        await _reject(
            ledger.reserve(**{**args, "request_key": uuid4().hex, "subject_cap_cny": D(".5")}),
            "VOICE_BUDGET_EXCEEDED",
        )
    elif trigger == "finish":
        assert (
            await ledger.finish(old, status="SUCCEEDED", metrics={}, estimated_cny=D(0))
            == "UNKNOWN_OUTCOME"
        )
    if trigger != "new":
        async with db_factory() as session:
            assert (await session.get(VoiceTurn, old)).status == "UNKNOWN_OUTCOME"
    new = await VoiceLedger(db_factory).reserve(**{**args, "request_key": uuid4().hex})
    assert (
        await ledger.finish(old, status="SUCCEEDED", metrics={}, estimated_cny=D(0))
        == "UNKNOWN_OUTCOME"
    )
    assert await ledger.abort_setup(old) == "UNKNOWN_OUTCOME"
    await ledger.finish(new, status="FAILED", metrics={}, estimated_cny=D(".6"))
    assert await _total(db_factory) == before + D("1.1")
    async with db_factory() as session:
        assert (await session.get(VoiceTurn, old)).status == "UNKNOWN_OUTCOME"


@pytest.mark.parametrize("change", ["revoked", "subject_id", "thread_id"])
async def test_finish_checks_binding_before_settlement(db_factory, change):
    args, ctx, key = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    before = await _total(db_factory)
    turn = await ledger.reserve(**args)
    if change == "revoked":
        await CoachBindings(db_factory).revoke(ctx, **key)
    else:
        async with db_factory.begin() as session:
            binding = await session.get(
                CoachBinding, (args["workspace_id"], args["conversation_id"])
            )
            setattr(binding, change, uuid4())
    for _ in range(2):
        assert (
            await ledger.finish(turn, status="SUCCEEDED", metrics={}, estimated_cny=D(".01"))
            == "CANCELLED"
        )
    async with db_factory() as session:
        assert (await session.get(VoiceTurn, turn)).metrics == {"failure_code": "revoked"}
    assert await _total(db_factory) == before + D(".5")


async def test_abort_setup_refunds_once_and_keeps_key(db_factory):
    args, _, _ = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    before = await _total(db_factory)
    turn = await ledger.reserve(**args)
    statuses = await asyncio.gather(*(ledger.abort_setup(turn) for _ in range(6)))
    assert statuses == ["CANCELLED"] * 6
    assert (
        await ledger.finish(turn, status="SUCCEEDED", metrics={}, estimated_cny=D(".1"))
        == "CANCELLED"
    )
    assert await _total(db_factory) == before
    async with db_factory() as session:
        row = await session.get(VoiceTurn, turn)
        assert row.metrics == {"failure_code": "setup"}
        assert row.charged_cny == row.estimated_cny == 0
    await _reject(ledger.reserve(**args), "VOICE_DUPLICATE")
    assert await ledger.reserve(**{**args, "request_key": uuid4().hex, "subject_cap_cny": D(".5")})


async def test_partial_writes_rollback(db_factory):
    args, _, _ = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    before = await _total(db_factory)

    def fail(*args):
        raise SQLAlchemyError("injected")

    event.listen(VoiceTurn, "after_insert", fail)
    try:
        await _reject(ledger.reserve(**args), "VOICE_LEDGER_UNAVAILABLE")
    finally:
        event.remove(VoiceTurn, "after_insert", fail)
    assert await _total(db_factory) == before
    turn = await ledger.reserve(**args)
    event.listen(VoiceTurn, "after_update", fail)
    try:
        await _reject(
            ledger.finish(turn, status="SUCCEEDED", metrics={}, estimated_cny=D(".2")),
            "VOICE_LEDGER_UNAVAILABLE",
        )
    finally:
        event.remove(VoiceTurn, "after_update", fail)
    assert await _total(db_factory) == before + D(".5")
    await _reject(ledger.reserve(**args), "VOICE_DUPLICATE")


async def test_finish_charges_original_day_and_never_reopens_key(db_factory):
    args, _, _ = await _account(db_factory)
    ledger = VoiceLedger(db_factory)
    before = await _total(db_factory)
    turn = await ledger.reserve(**args)
    # Simulate an admission just before the UTC day changed without changing any clock.
    async with db_factory.begin() as session:
        row = await session.get(VoiceTurn, turn)
        today = await session.get(VoiceDailyTotal, row.budget_day)
        yesterday = row.budget_day - timedelta(days=1)
        prior = await session.get(VoiceDailyTotal, yesterday)
        if prior is None:
            prior = VoiceDailyTotal(budget_day=yesterday, charged_cny=D(0))
            session.add(prior)
        old_total = prior.charged_cny
        today.charged_cny -= row.reserved_cny
        prior.charged_cny += row.reserved_cny
        row.budget_day = yesterday
    await ledger.finish(turn, status="SUCCEEDED", metrics={}, estimated_cny=D(".25"))
    assert await _total(db_factory) == before
    async with db_factory() as session:
        prior = await session.get(VoiceDailyTotal, yesterday)
        assert prior.charged_cny == old_total + D(".25")
    await _reject(ledger.reserve(**args), "VOICE_DUPLICATE")
    assert await ledger.reserve(**{**args, "request_key": uuid4().hex, "subject_cap_cny": D(".5")})
