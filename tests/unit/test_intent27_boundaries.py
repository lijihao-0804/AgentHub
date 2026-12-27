"""Synthetic voice quota and accounting boundaries. No external services."""

import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.api import voice_service
from apps.api.routes.voice import Media
from apps.api.voice_quota import VoiceQuota
from apps.api.voice_service import AuthorizedProvider
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.model_admission import _MODEL_TAKE, _UNDO
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.voice.contracts import Usage
from packages.voice.profile import FOREGROUND_TIER
from tests.unit.test_convergence_meter_voice import book as book
from tests.unit.test_review27_team5_voice import _state
from tests.unit.test_voice_transport import lab as lab
from tests.unit.test_voice_transport import start, until

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("stage", ["asr", "tts", "classifier", "foreground", "expert"])
async def test_voice_denied_handoff_compensates_only_its_model(lab, monkeypatch, stage):
    ctx = lab.grant.access.context
    state, redis = _state(ctx)
    quota = VoiceQuota(state, ctx)
    target = SimpleNamespace(recognize=AsyncMock(side_effect=TimeoutError("lost reply")))
    provider = AuthorizedProvider(target, None, lab.grant, asyncio.Event(), quota=quota)
    check = AsyncMock()
    monkeypatch.setattr(voice_service, "recheck_voice", check)
    take = [0, 1_800_000_000]
    redis.eval.side_effect = [take, 1] if stage == "asr" else [take, take, 1]
    try:
        if stage != "asr":
            # A prior dispatch with no reply must retain its own debit.
            with pytest.raises(TimeoutError):
                await provider.recognize(None, Usage())
        check.side_effect = AgentHubError("FORBIDDEN", "denied", 403)
        with pytest.raises(AgentHubError, match="denied"):
            if stage == "asr":
                await provider.recognize(None, Usage())
            elif stage == "tts":
                async with provider.speaker(Usage()):
                    pytest.fail("denied speaker opened")
            else:
                await anext(provider.generate([], purpose=stage, max_tokens=1, usage=Usage()))
        assert target.recognize.await_count == int(stage != "asr")
        assert quota.dispatched is (stage != "asr")
        calls = [call.args for call in redis.eval.await_args_list]
        assert len(calls) == (2 if stage == "asr" else 3)
        assert all(call[0].endswith(_MODEL_TAKE) for call in calls[:-1])
        debit, undo = calls[-2:]
        assert undo[0].endswith(_UNDO)
        # Number of keys, original keys, and the exact lease ID.
        assert undo[1 : debit[1] + 3] == debit[1 : debit[1] + 3]
        if stage != "asr":
            assert calls[0][debit[1] + 2] != debit[debit[1] + 2]
    finally:
        await state.workspace_model_quota.aclose()


@pytest.mark.parametrize("lost", ["admission", "undo"])
async def test_lost_quota_receipt_never_repeats_an_operation(lab, monkeypatch, lost):
    ctx = lab.grant.access.context
    state, redis = _state(ctx)
    quota = VoiceQuota(state, ctx)
    provider = AuthorizedProvider(lab.provider, None, lab.grant, asyncio.Event(), quota=quota)
    denied = AsyncMock(side_effect=AgentHubError("FORBIDDEN", "denied", 403))
    monkeypatch.setattr(voice_service, "recheck_voice", denied)
    redis.eval.side_effect = (
        [TimeoutError()] if lost == "admission" else [[0, 1_800_000_000], TimeoutError()]
    )
    try:
        expected = ModelAttemptBudgetError if lost == "admission" else AgentHubError
        with pytest.raises(expected):
            await provider.recognize(None, Usage())
        assert not lab.provider.calls and not quota.dispatched
        scripts = [call.args[0] for call in redis.eval.await_args_list]
        assert scripts == ([_MODEL_TAKE] if lost == "admission" else [_MODEL_TAKE, _UNDO])
    finally:
        await state.workspace_model_quota.aclose()


async def test_refusal_after_asr_handoff_never_aborts_the_turn(lab, monkeypatch):
    entered = 0

    async def recognize(frames, usage):
        nonlocal entered
        entered += 1
        # The adapter already owns this call when the next frame is denied.
        lab.full.side_effect = AgentHubError("FORBIDDEN", "denied", 403)
        await anext(frames)
        pytest.fail("a denied frame reached ASR")

    monkeypatch.setattr(lab.provider, "recognize", recognize)
    with lab.open() as ws:
        start(ws)
        until(ws, "error")
    assert entered == 1
    lab.ledger.abort_setup.assert_not_awaited()
    lab.ledger.finish.assert_awaited_once()
    receipt = lab.ledger.finish.await_args.kwargs
    assert receipt["status"] == "FAILED" and receipt["estimated_cny"] is None
    assert receipt["metrics"]["usage_complete"] is False


@pytest.mark.parametrize("swept", [False, True])
@pytest.mark.parametrize("unpriced", [False, True])
async def test_first_expired_receipt_keeps_cost_and_unknown_once(book, swept, unpriced):
    ledger, reserve, total, _ = book
    row = await reserve()
    row.expires_at = row.created_at - timedelta(seconds=1)
    if swept:
        # State committed by a later admission before the original receipt arrived.
        row.status, row.finished_at = "UNKNOWN_OUTCOME", row.created_at
    media = Media(None, None, asyncio.Event())
    media.stats.usage = Usage(
        asr_seconds=1,
        tts_characters=7000,
        foreground_in=FOREGROUND_TIER + 1 if unpriced else 100,
        foreground_out=1,
    )
    metrics, amount = media.receipt(None, None)
    assert amount > row.reserved_cny
    for _ in range(2):
        assert (
            await ledger.finish(row.id, status="SUCCEEDED", metrics=metrics, estimated_cny=amount)
            == "UNKNOWN_OUTCOME"
        )
    assert await ledger.abort_setup(row.id) == "UNKNOWN_OUTCOME"
    assert row.estimated_cny == row.charged_cny == amount
    assert total.charged_cny == Decimal(".2") + amount
    assert row.metrics.get("unpriced_usage", False) is unpriced
    if swept:
        assert row.finished_at == row.created_at


async def test_late_unpriced_usage_without_an_amount_preserves_the_hold(book):
    ledger, reserve, total, _ = book
    row = await reserve()
    row.expires_at = row.created_at - timedelta(seconds=1)
    row.status, row.finished_at = "UNKNOWN_OUTCOME", row.created_at
    original = total.charged_cny
    await ledger.abort_setup(row.id)
    for _ in range(2):
        result = await ledger.finish(
            row.id,
            status="FAILED",
            metrics={"unpriced_usage": True, "usage_complete": False},
            estimated_cny=None,
        )
        assert result == "UNKNOWN_OUTCOME"
        assert row.metrics == {"unpriced_usage": True, "usage_complete": False}
    assert total.charged_cny == original and row.charged_cny == row.reserved_cny
