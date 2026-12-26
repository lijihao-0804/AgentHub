"""DEV08. In-memory signed frames, real Media guards and panel generations."""

import asyncio
import json
from contextlib import AsyncExitStack, aclosing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api.coach_revocation import revoke_subscribers
from apps.api.routes import voice
from apps.api.voice_interview import questions
from packages.core.errors.exceptions import AgentHubError
from packages.voice.contracts import VoiceError
from tests.unit.test_convergence_voice_grant import FRAME, NOW, _proof
from tests.unit.test_convergence_voice_grant import grant as grant

pytestmark = pytest.mark.asyncio
SCOPE = "a" * 64
PCM = b"\x01\x00" * 1600


@pytest.fixture
def panel(grant, monkeypatch):
    grant.access.context.workspace_id = str(uuid4())
    grant.access.context.user_id = str(uuid4())
    monkeypatch.setattr(voice, "os", SimpleNamespace(getenv=lambda *_: "0"))
    monkeypatch.setattr(voice, "time", lambda: NOW)
    monkeypatch.setattr(voice, "recheck_voice", AsyncMock())
    monkeypatch.setattr(voice, "recheck_delivery", AsyncMock())
    ws = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace()),
        scope={},
        send_bytes=AsyncMock(),
        send_json=AsyncMock(),
    )
    history = questions(ws.app)
    try:
        yield ws, history, grant
    finally:
        history.close()


def _open(panel, scope=SCOPE, **times):
    ws, history, first = panel
    current = replace(first, request_key=uuid4().hex)
    slot, _ = history.begin(current)
    stop = asyncio.Event()
    ws.app.state.coach_subscriptions = {current.thread_id: {stop}}
    packets = asyncio.Queue()
    obj = FRAME.copy()
    if scope is not None:
        extra = {"scope_digest": scope} if scope else {}
        obj["proof"] = _proof(current, **times, **extra)
    for event in ({"text": json.dumps(obj)}, {"bytes": PCM}, {"text": '{"type":"commit"}'}):
        packets.put_nowait({"type": "websocket.receive", **event})
    socket = SimpleNamespace(**vars(ws), receive=packets.get)
    media = voice.Media(socket, current, stop)
    media.panel = slot
    slot.running = stop
    media.exercise.prior = slot.practice
    return media


async def _consume(media):
    async def drain():
        return [chunk async for chunk in media._authorized_frames()]

    async with asyncio.timeout(2):
        assert await media.guarded(drain()) == [PCM]
    assert media.exercise.state is not None


async def _seed(panel):
    async with aclosing(_open(panel)) as media:
        await _consume(media)
        prior = replace(media.exercise.state, round=1)
        panel[1].finish_practice(media.grant.thread_id, media.panel, prior)
        return prior, media.panel.timer.when()


@pytest.mark.parametrize("other", ["b" * 64, "", None])
async def test_identical_material_cannot_switch_repository_or_downgrade(panel, other):
    prior, deadline = await _seed(panel)
    async with aclosing(_open(panel, other)) as media:
        with pytest.raises(VoiceError, match="^protocol$"):
            await _consume(media)
        assert media.input_size == 0 and media.exercise.state is None
        assert media.panel.site_scope == SCOPE
        assert media.panel.timer.when() == deadline
    async with aclosing(_open(panel)) as renewed:
        await _consume(renewed)
        assert renewed.exercise.state is prior


async def test_expired_new_proof_cannot_refresh_prior(panel):
    _, deadline = await _seed(panel)
    async with aclosing(_open(panel, issued=NOW - 60, expires=NOW)) as media:
        with pytest.raises(VoiceError, match="^protocol$"):
            await _consume(media)
        assert media.panel.timer.when() == deadline
        assert media.input_size == 0
        media.panel.timer.cancel()
    async with aclosing(_open(panel, "b" * 64)) as fresh:
        await _consume(fresh)
        assert fresh.exercise.state.round == 0


@pytest.mark.parametrize("reason", ["keep", "withdraw", "expired", "unavailable"])
async def test_after_first_pcm_pending_and_late_delivery(panel, monkeypatch, reason):
    ws, history, access = panel
    prior, _ = await _seed(panel)
    entered, release = asyncio.Event(), asyncio.Event()

    async def check(*_):
        entered.set()
        await release.wait()
        if reason == "unavailable":
            raise AgentHubError("VOICE_UNAVAILABLE", "Unavailable.", 503)

    async with aclosing(_open(panel)) as media:
        await _consume(media)
        await media.emit(PCM)
        ws.send_bytes.assert_awaited_once_with(PCM)
        monkeypatch.setattr(voice, "recheck_delivery", check)
        pending = asyncio.create_task(media.emit(PCM))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if reason == "withdraw":
                revoke_subscribers(ws, access.thread_id)
            elif reason == "expired":
                monkeypatch.setattr(voice, "time", lambda: NOW + 60)
        finally:
            release.set()
        if reason == "keep":
            await pending
            await media.deliver_done("下一题")
            assert ws.send_bytes.await_count == 2
            ws.send_json.assert_awaited_once()
            return
        with pytest.raises(AgentHubError if reason == "unavailable" else VoiceError):
            await pending
        with pytest.raises(VoiceError, match="^revoked$"):
            await media.deliver_done("迟到")
        assert ws.send_bytes.await_count == 1
        ws.send_json.assert_not_awaited()
    history.finish_practice(access.thread_id, media.panel, prior)
    async with aclosing(_open(panel, "b" * 64, expires=NOW + 90)) as fresh:
        await _consume(fresh)
        assert fresh.exercise.state.round == 0


async def test_replaced_generation_rejects_late_publish_and_cleanup(panel):
    ws, history, access = panel
    async with aclosing(_open(panel)) as old:
        await _consume(old)
        revoke_subscribers(ws, access.thread_id)
        async with aclosing(_open(panel, "b" * 64)) as fresh:
            await _consume(fresh)
            new = replace(fresh.exercise.state, round=2)
            history.finish_practice(access.thread_id, fresh.panel, new)
            history.finish_practice(access.thread_id, old.panel, old.exercise.state)
    async with aclosing(_open(panel, "b" * 64)) as next_turn:
        await _consume(next_turn)
        assert next_turn.exercise.state is new


@pytest.mark.parametrize("change", ["keep", "discard", "switch", "timer_only"])
async def test_panel_change_during_final_recheck_prevents_late_done(panel, monkeypatch, change):
    ws, history, access = panel
    entered, release = asyncio.Event(), asyncio.Event()
    async with AsyncExitStack() as stack:
        old = await stack.enter_async_context(aclosing(_open(panel)))
        await _consume(old)
        old.exercise.result = old.exercise.state

        async def final_check(socket, grant, *_):
            if socket is old.ws:
                assert grant is old.grant
                entered.set()
                await release.wait()

        monkeypatch.setattr(voice, "recheck_voice", final_check)
        done = asyncio.create_task(old.guarded(old.deliver_done("旧轮终稿")))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if change == "discard":
                history.discard(access.thread_id)
            elif change == "switch":
                fresh = await stack.enter_async_context(aclosing(_open(panel, "b" * 64)))
                await _consume(fresh)
                assert fresh.panel.site_scope == "b" * 64
            elif change == "timer_only":
                # Exercise closed() independently of the running socket wakeup.
                old.panel.timer.cancel()
            assert old.stop.is_set() == (change in {"discard", "switch"})
            ws.send_json.assert_not_called()
            release.set()
            if change == "keep":
                await asyncio.wait_for(done, 2)
                ws.send_json.assert_awaited_once()
                response = ws.send_json.await_args.args[0]
                assert (response["type"], response["text"]) == ("done", "旧轮终稿")
            else:
                with pytest.raises(VoiceError, match="^revoked$"):
                    await asyncio.wait_for(done, 2)
                ws.send_json.assert_not_called()
                history.finish_practice(access.thread_id, old.panel, old.exercise.result)
                assert old.panel.practice is None
                if change == "switch":
                    assert fresh.panel.practice is None
                    assert not fresh.closed()
        finally:
            release.set()
            done.cancel()
            await asyncio.gather(done, return_exceptions=True)


async def test_withdraw_while_done_is_blocked_cancels_handoff_and_timer(panel):
    ws, history, access = panel
    prior, _ = await _seed(panel)
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def stalled(_):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    ws.send_json.side_effect = stalled
    async with aclosing(_open(panel)) as media:
        await _consume(media)
        await media.emit(PCM)
        media.exercise.result = prior
        done = asyncio.create_task(media.guarded(media.deliver_done("合成问题")))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            revoke_subscribers(ws, access.thread_id)
            with pytest.raises(VoiceError, match="^revoked$"):
                await asyncio.wait_for(done, 2)
        finally:
            done.cancel()
            await asyncio.gather(done, return_exceptions=True)
        assert cancelled.is_set()
        ws.send_json.assert_awaited_once()
    assert media.proof_timer.cancelled()
    history.finish_practice(access.thread_id, media.panel, prior)
    async with aclosing(_open(panel, "b" * 64)) as fresh:
        await _consume(fresh)
        assert fresh.exercise.state.round == 0
