"""Group 5 local regression checks. No transport beyond ASGI, no real provider."""

import asyncio
import hmac
from contextlib import aclosing
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api import coach_keys, coach_revocation, voice_access, voice_interview
from apps.api.coach_boundary import CoachBoundary
from apps.api.coach_privacy import check_private_input
from apps.api.routes import voice
from apps.api.voice_access import VoiceStop
from apps.api.voice_quota import VoiceQuota
from packages.core.errors.exceptions import AgentHubError
from packages.core.http.quota import QuotaError
from packages.core.http.quota_policy import ProfileBound, WorkspaceQuotaPolicy
from packages.model_gateway.quota import WorkspaceQuotas
from packages.model_gateway.run_budget_adapter import ModelAttemptBudgetError
from packages.voice import practice, profile
from packages.voice.contracts import ASR, EXPERT, FOREGROUND, TTS, Usage, VoiceError
from packages.voice.practice_turn import PracticeTurn
from tests.unit.test_convergence_meter_voice import book as book
from tests.unit.test_voice_access import CONV
from tests.unit.test_voice_access import case as case
from tests.unit.test_voice_interview import grant
from tests.unit.test_voice_transport import lab as lab
from tests.unit.test_voice_transport import start, until


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["local", "remote", "terminal"])
async def test_sse_delivery_window(monkeypatch, decision):
    clock = [1.0]
    monkeypatch.setattr(coach_revocation, "monotonic", lambda: clock[0])
    check = AsyncMock()
    delta = b"event: message.delta\ndata: {}\n\n"
    path = f"/api/v1/coach/conversations/{uuid4()}/turns/stream"
    sent = AsyncMock()

    async def inner(scope, receive, send):
        scope["agenthub.coach.check"] = check
        await send({"type": "http.response.start", "status": 200, "headers": []})
        for _ in range(60):
            await send({"type": "http.response.body", "body": delta, "more_body": True})
        assert check.await_count == 2
        if decision == "local":
            scope["agenthub.coach.stop"].set()
        else:
            check.side_effect = AgentHubError("FORBIDDEN", "Denied", 403)
            if decision == "remote":
                clock[0] += 0.201
        body = delta if decision != "terminal" else b"event: run.completed\ndata: {}\n\n"
        await send({"type": "http.response.body", "body": body})

    await CoachBoundary(inner)(
        dict(type="http", method="POST", path=path, raw_path=path.encode()), AsyncMock(), sent
    )
    assert sent.await_count == 62
    assert sent.await_args.args[0]["body"] == b""
    assert check.await_count == (2 if decision == "local" else 3)


@pytest.mark.asyncio
async def test_subscribed_pcm_windows_are_per_socket_and_per_direction(monkeypatch):
    clock = [1.0]
    monkeypatch.setattr(coach_revocation, "monotonic", lambda: clock[0])
    full, check = AsyncMock(), AsyncMock()
    monkeypatch.setattr(voice, "recheck_voice", full)
    monkeypatch.setattr(voice, "recheck_delivery", check)
    ws = SimpleNamespace(send_bytes=AsyncMock())
    async with aclosing(voice.Media(ws, grant(), VoiceStop())) as media:
        media.committed = media.started
        for _ in range(50):
            media.queue.put_nowait(b"aa")
            await media.emit(b"bb")
        media.queue.put_nowait(None)
        assert len([v async for v in media._authorized_frames()]) == 50
        # First playback plus first upload and explicit EOF. Later output
        # packets share one additional binding read.
        assert full.await_count == 3 and check.await_count == 1
        async with aclosing(voice.Media(ws, grant(), VoiceStop())) as sibling:
            sibling.committed = sibling.started
            await sibling.emit(b"aa")
            await sibling.emit(b"aa")
            assert check.await_count == 2
            sibling.stop.set()
            with pytest.raises(VoiceError, match="revoked"):
                await sibling.emit(b"aa")
        clock[0] += 0.201
        check.side_effect = AgentHubError("FORBIDDEN", "Denied", 403)
        with pytest.raises(AgentHubError):
            await media.emit(b"aa")
        assert media.denied.is_set() and ws.send_bytes.await_count == 52


@pytest.mark.asyncio
async def test_panel_capacity_cannot_evict_live_or_foreign_panel(monkeypatch):
    monkeypatch.setattr(voice_interview, "_MAX_PANELS", 1)
    history = voice_interview.InterviewQuestions()
    owner = grant()
    slot, _ = history.begin(owner)
    running = slot.running = VoiceStop()
    try:
        for candidate in (grant(), replace(owner, thread_id=uuid4())):
            with pytest.raises(VoiceError, match="voice_busy"):
                history.begin(candidate)
            assert not running.is_set() and not slot.timer.cancelled()
        slot.running = None
        with pytest.raises(VoiceError, match="voice_busy"):
            history.begin(grant())
        assert not slot.timer.cancelled()
    finally:
        history.close()


@pytest.mark.asyncio
async def test_panel_on_wrong_worker_is_rejected_before_charge(book):
    _, reserve, _, db = book
    db.execute.return_value = SimpleNamespace(one_or_none=lambda: (uuid4(), True))
    with pytest.raises(AgentHubError, match="Reopen") as error:
        await reserve()
    assert error.value.code == "VOICE_PANEL_UNAVAILABLE"
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_dedicated_route_required_before_admission(monkeypatch):
    auth = AsyncMock()
    monkeypatch.setattr(voice, "authorize_voice", auth)
    ws = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(dedicated_coach=False)), close=AsyncMock()
    )
    await voice.voice(ws, uuid4())
    auth.assert_not_awaited()
    ws.close.assert_awaited_once_with(code=1008)


def test_service_and_signing_keys_have_independent_rotation(monkeypatch):
    env = {name: uuid4().hex for name in (coach_keys.BEARER, coach_keys.VOICE, coach_keys.LEARNING)}
    monkeypatch.setattr(coach_keys, "time", SimpleNamespace(time=lambda: 100))
    for domain, key in tuple(env.items()):
        old = uuid4().hex
        rotated = env | {domain + "_PREVIOUS": old, domain + "_PREVIOUS_UNTIL": "101"}
        assert coach_keys.keys(rotated, domain) == (key, old)
        rotated[domain + "_PREVIOUS_UNTIL"] = "100"
        assert coach_keys.keys(rotated, domain) == (key,)
        signature = hmac.digest(key.encode(), b"synthetic", "sha256").hex()
        for target in env:
            assert coach_keys.signed(env, target, b"synthetic", signature) == (target == domain)
            if target != domain:
                assert not coach_keys.keys(env | {target: key}, domain)
    for key in coach_keys.SECRET_NAMES:
        secret = uuid4().hex
        monkeypatch.setenv(key, secret)
        with pytest.raises(AgentHubError):
            check_private_input("review", {"value": secret})


@pytest.mark.parametrize("value", ['"abcde', "a\nbcd", 'ab"cdef', "x\rvalue"])
def test_structured_values_are_never_parsed_as_source(value):
    with pytest.raises(AgentHubError) as err:
        check_private_input("review", {"nested": [{"api_key": value}]})
    assert err.value.code == "COACH_PRIVATE_INPUT" and value not in str(err.value)


def test_practice_history_is_bounded_and_repetition_has_a_default():
    state = practice.PracticeState(practice.Brief("开发", "", "fundamentals"))
    with pytest.raises(VoiceError, match="invalid_interview_state"):
        replace(state, history=tuple(practice._Exchange(i, "示例？") for i in range(1, 5)))
    step = practice.plan(state, "开始面试")
    text = "已问过的问题？"
    history = [SimpleNamespace(question=text)]
    turn = PracticeTurn(state=SimpleNamespace(history=history, brief=state.brief))
    for _ in range(5):
        followup = turn._distinct(text, step, "")
        assert followup not in [q.question for q in history]
        history.append(SimpleNamespace(question=followup))
    assert turn._distinct(text, step, "") == text


def test_before_dispatch_setup_failure_aborts_once(lab, monkeypatch):
    def busy(*_):
        raise VoiceError("voice_busy")

    monkeypatch.setattr(voice_interview.InterviewQuestions, "begin", busy)
    with lab.open() as ws:
        assert ws.receive_json()["type"] == "error"
    lab.ledger.abort_setup.assert_awaited_once()
    lab.ledger.finish.assert_not_awaited()
    assert not lab.provider.calls


def test_after_dispatch_recovery_never_replays_or_releases(lab):
    lab.ledger.finish.side_effect = [RuntimeError("unavailable"), "UNKNOWN_OUTCOME"]
    with lab.open() as ws:
        start(ws)
        until(ws, "pcm")
        until(ws, "error")
    assert lab.ledger.finish.await_count == 2
    assert lab.ledger.finish.await_args.kwargs["status"] == "UNKNOWN_OUTCOME"
    lab.ledger.abort_setup.assert_not_awaited()
    lab.ledger.reserve.assert_awaited_once()
    assert lab.provider.calls.count("asr") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", [True, False])
async def test_known_cost_not_capped_and_unknown_tier_never_finalizes(book, tier):
    ledger, reserve, total, _ = book
    row = await reserve()
    media = voice.Media(None, None, asyncio.Event())
    media.stats.usage = Usage(
        asr_seconds=1,
        tts_characters=7000,
        foreground_in=128001 if tier else 100,
        foreground_out=1,
    )
    metrics, cost = media.receipt(None, None)
    assert cost > profile.RESERVATION
    status = await ledger.finish(row.id, status="SUCCEEDED", metrics=metrics, estimated_cny=cost)
    assert status == ("UNKNOWN_OUTCOME" if tier else "SUCCEEDED")
    assert row.charged_cny == cost and total.charged_cny == cost + Decimal(".2")
    assert row.metrics["usage_complete"] is (not tier)


def _state(ctx, currency="CNY"):
    redis = SimpleNamespace(
        time=AsyncMock(return_value=(1_800_000_000, 0)),
        eval=AsyncMock(return_value=0),
        zrem=AsyncMock(),
    )
    credential = uuid4()
    policy = WorkspaceQuotaPolicy(
        organization_id=ctx.organization.organization_id,
        workspace_id=ctx.workspace_id,
        currency=currency,
        run_inflight=3,
        run_rpm=20,
        model_inflight=4,
        model_rpm=60,
        model_tpm=1_000_000,
        daily_micros=20_000_000,
        monthly_micros=600_000_000,
        bounds=tuple(
            ProfileBound(
                profile_id=uuid4(),
                credential_id=credential,
                model=model,
                max_tokens=2048,
                max_context_tokens=40_000,
                temperature=Decimal("0.1"),
                timeout_seconds=90,
                operation="stream",
                provider="aliyun-voice",
                tokens=40_000,
                cost_micros=600_000,
                basis_identity="voice:" + profile.voice_profile_hash(),
            )
            for model in (ASR, TTS, EXPERT, FOREGROUND)
        ),
    )
    settings = SimpleNamespace(workspace_quotas=(policy,), workspace_quota_lease_ms=30000)
    state = SimpleNamespace(
        settings=settings, workspace_model_quota=WorkspaceQuotas(redis, settings)
    )
    return state, redis


@pytest.mark.asyncio
async def test_run_and_model_limits_with_actual_workspace_quota_and_fake_redis(lab):
    ctx = lab.grant.access.context
    state, redis = _state(ctx)
    quota = VoiceQuota(state, ctx)
    async with quota.execution(uuid4()):
        for model in (ASR, TTS, EXPERT, FOREGROUND):
            async with quota.dispatch(model):
                pass
    assert redis.eval.await_count == redis.zrem.await_count == 5
    for call in redis.eval.await_args_list[1:]:
        assert "model:leases" in call.args[2] and "CNY" in call.args
        assert 600_000 in call.args and 40_000 in call.args
    with pytest.raises(QuotaError):
        VoiceQuota(state, ctx.model_copy(update={"workspace_id": str(uuid4())}))
    with pytest.raises(QuotaError):
        VoiceQuota(_state(ctx, "USD")[0], ctx)
    redis.eval.return_value = 3
    with pytest.raises(ModelAttemptBudgetError) as denied:
        async with quota.dispatch(EXPERT):
            pytest.fail("a refused dispatch reached the adapter")
    assert denied.value.code == "WORKSPACE_COST_LIMIT"
    await state.workspace_model_quota.aclose()


@pytest.mark.asyncio
async def test_cny_adapter_cannot_ignore_frozen_usd_ceiling(case):
    case.check.return_value.runtime["max_cost_micro_usd"] = 10
    with pytest.raises(AgentHubError) as error:
        await voice_access.authorize_voice(case.ws, CONV)
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_cancel_at_reservation_commit_aborts_without_a_dispatch():
    started, release = asyncio.Event(), asyncio.Event()
    turn = uuid4()

    async def commit():
        started.set()
        await release.wait()
        return turn

    ledger = SimpleNamespace(reserve=commit, abort_setup=AsyncMock(), finish=AsyncMock())
    request = asyncio.create_task(voice._reserve(ledger))
    async with asyncio.timeout(2):
        await started.wait()
        request.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    ledger.abort_setup.assert_awaited_once_with(turn)
    ledger.finish.assert_not_awaited()
