"""Synthetic voice transactions and SSE only. No database, sockets or credentials."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.voice import profile
from packages.voice.contracts import EXPERT, Usage, VoiceError
from packages.voice.ledger import VoiceLedger
from packages.voice.models import VoiceDailyTotal
from packages.voice.provider import AliyunVoiceProvider

pytestmark = pytest.mark.asyncio


@pytest.fixture
def book():
    # Script database observations only. Exercise real reservation and settlement
    # arithmetic, including the repeated terminal read on the same row.
    factory = MagicMock()
    db = factory.begin.return_value.__aenter__.return_value
    db.add = MagicMock()
    now = datetime.now(UTC)
    total = VoiceDailyTotal(budget_day=now.date(), charged_cny=D(".2"))
    args = dict(
        workspace_id=uuid4(),
        subject_id=uuid4(),
        conversation_id=uuid4(),
        thread_id=uuid4(),
        agent_version_id=uuid4(),
        request_key=uuid4().hex,
        profile_hash="a" * 64,
        cap_cny=D("1"),
        subject_cap_cny=D("1"),
        reserve_cny=D(".5"),
        lifetime_cap_cny=D("1"),
    )
    db.scalar = AsyncMock(return_value=now)
    db.scalars = AsyncMock(return_value=SimpleNamespace(one=lambda: total))
    db.execute = AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: None))
    db.get = AsyncMock(
        return_value=SimpleNamespace(
            thread_id=args["thread_id"],
            subject_id=args["subject_id"],
            revoked_at=None,
        )
    )

    async def reserve(*, duplicate=None, active=None, subject=D(0), lifetime=D(".2")):
        db.scalar.side_effect = [
            args["thread_id"],
            now,
            duplicate,
            active,
            subject,
            now,
            lifetime,
            None,
        ]
        try:
            key = await ledger.reserve(**args)
        finally:
            db.scalar.side_effect = None
        row = db.add.call_args.args[0]
        assert row.id == key and row.status == "RESERVED"
        assert row.charged_cny == row.reserved_cny == D(".5")
        assert total.charged_cny == D(".7")
        db.execute.return_value = SimpleNamespace(one_or_none=lambda: row)
        db.scalars.side_effect = lambda statement: SimpleNamespace(
            one=lambda: (
                total if statement.column_descriptions[0]["entity"] is VoiceDailyTotal else row
            )
        )
        return row

    ledger = VoiceLedger(factory)
    return ledger, reserve, total, db


@pytest.mark.parametrize(
    "denial,code",
    [
        ({"duplicate": uuid4()}, "VOICE_DUPLICATE"),
        ({"active": uuid4()}, "VOICE_BUSY"),
        ({"subject": D(".51")}, "VOICE_BUDGET_EXCEEDED"),
        ({"lifetime": D(".51")}, "VOICE_BUDGET_EXCEEDED"),
        ({}, "VOICE_BUDGET_EXCEEDED"),
    ],
)
async def test_denial_does_not_add_attempt_or_charge(book, denial, code):
    _, reserve, total, db = book
    if not denial:
        total.charged_cny = D(".51")
    before = total.charged_cny
    with pytest.raises(AgentHubError) as exc:
        await reserve(**denial)
    assert exc.value.code == code
    db.add.assert_not_called()
    assert total.charged_cny == before


@pytest.mark.parametrize(
    "status,estimate,metrics,charge",
    [
        ("CANCELLED", D(0), {"failure_code": "cancelled"}, ".5"),
        ("UNKNOWN_OUTCOME", None, {}, ".5"),
        ("FAILED", D(".6"), {}, ".6"),
        ("SUCCEEDED", None, {}, ".5"),
        ("SUCCEEDED", D(".1"), {"usage_complete": False}, ".5"),
        ("SUCCEEDED", D(0), {"usage_complete": True}, ".5"),
        ("SUCCEEDED", D(".1"), {"expert_in": 7}, ".5"),
        ("SUCCEEDED", D(".1"), {"usage_complete": True}, ".1"),
        ("SUCCEEDED", D(".1"), {}, ".1"),
    ],
)
async def test_one_settlement_and_no_late_release(book, status, estimate, metrics, charge):
    ledger, reserve, total, _ = book
    row = await reserve()
    assert (
        await ledger.finish(row.id, status=status, metrics=metrics, estimated_cny=estimate)
        == status
    )
    assert await ledger.abort_setup(row.id) == status
    assert await ledger.finish(row.id, status="FAILED", metrics={}, estimated_cny=D(1)) == status
    assert row.charged_cny == D(charge)
    assert total.charged_cny == D(".2") + D(charge)


@pytest.mark.parametrize("expired", [False, True])
async def test_only_confirmed_setup_abort_releases_once(book, expired):
    ledger, reserve, total, _ = book
    row = await reserve()
    if expired:
        row.expires_at = row.created_at - timedelta(seconds=1)
    for _ in range(2):
        assert await ledger.abort_setup(row.id) == ("UNKNOWN_OUTCOME" if expired else "CANCELLED")
    assert total.charged_cny == (D(".7") if expired else D(".2"))


def frame(choices, **extra):
    event = dict(model=EXPERT, choices=choices, **extra)
    return b"data: " + json.dumps(event).encode() + b"\n\n"


@pytest.mark.parametrize(
    "case", ["early", "duplicate", "empty", "cancel", "cut", "ok", "inline", "mismatch"]
)
async def test_one_post_per_attempt_and_terminal_receipt_only(case):
    counts = dict(prompt_tokens=7, completion_tokens=2)
    if case == "mismatch":
        counts["total_tokens"] = 8
    receipt = frame([], usage=counts)
    text = "   " if case == "empty" else "合成"
    body = frame([dict(delta={"content": text})])
    stop = frame([dict(delta={}, finish_reason="stop")])
    if case == "early":
        body += receipt + stop
    elif case == "inline":
        body += frame([dict(delta={}, finish_reason="stop")], usage=dict(counts, total_tokens=9))
    else:
        body += stop + receipt
    if case == "duplicate":
        body += receipt
    if case != "cut":
        body += b"data: [DONE]\n\n"
    calls = []

    def reply(request):
        calls.append(request.method)
        return httpx.Response(200, content=body)

    provider = AliyunVoiceProvider("ws-lab.cn-beijing.maas.aliyuncs.com", "synthetic")
    await provider.aclose()
    usage = Usage(asr_seconds=1, tts_characters=4)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False) as client:
        provider._http = client
        stream = provider.generate([], purpose="expert", max_tokens=80, usage=usage)
        if case == "cancel":
            assert await anext(stream) == text
            await stream.aclose()
        elif case in {"duplicate", "empty", "cut"}:
            with pytest.raises(VoiceError):
                await collect(stream)
        else:
            assert await collect(stream) == [text]
    assert calls == ["POST"]
    confirmed = case in {"ok", "inline"}
    assert usage.complete == confirmed
    assert (profile.estimate(usage, expert=True, classifier=False) is not None) == confirmed
    if case != "cancel":
        assert (usage.expert_in, usage.expert_out) == (7, 2)


async def collect(stream):
    return [chunk async for chunk in stream]


async def test_cancel_after_usage_before_done_keeps_one_reservation(book):
    ledger, reserve, total, _ = book
    row = await reserve()
    wait = asyncio.Event()
    closed = asyncio.Event()
    calls = []

    class Tail(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame([dict(delta={"content": "合成"}, finish_reason="stop")])
            yield frame([], usage={"prompt_tokens": 7, "completion_tokens": 2})
            wait.set()
            await asyncio.Future()

        async def aclose(self):
            closed.set()

    def reply(request):
        calls.append((request.method, row.status, total.charged_cny))
        return httpx.Response(200, stream=Tail())

    provider = AliyunVoiceProvider("ws-lab.cn-beijing.maas.aliyuncs.com", "synthetic")
    await provider.aclose()
    usage = Usage(asr_seconds=1, tts_characters=4)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False) as client:
        provider._http = client
        stream = provider.generate([], purpose="expert", max_tokens=80, usage=usage)
        task = asyncio.create_task(collect(stream))
        try:
            await asyncio.wait_for(wait.wait(), 2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert calls == [("POST", "RESERVED", D(".7"))] and closed.is_set()
    assert usage == Usage(
        asr_seconds=1, tts_characters=4, expert_in=7, expert_out=2, complete=False
    )
    amount = profile.estimate(usage, expert=True, classifier=False)
    assert amount is None
    metrics = {"usage_complete": False, "expert_in": 7, "expert_out": 2}
    await ledger.finish(row.id, status="CANCELLED", metrics=metrics, estimated_cny=amount)
    late = await ledger.finish(row.id, status="SUCCEEDED", metrics={}, estimated_cny=D(".1"))
    assert late == "CANCELLED" and row.metrics == metrics and total.charged_cny == D(".7")
