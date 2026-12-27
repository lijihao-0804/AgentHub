"""Real ASGI transport + orchestrator. Bindings and billing stores are test doubles."""

import asyncio
import json
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from apps.api import voice_service
from apps.api.coach_auth import CoachAccess
from apps.api.routes import voice, voice_evaluation
from apps.api.voice_access import VoiceGrant
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from tests.voice_fake import FakeProvider


@pytest.fixture
def lab(monkeypatch):
    ctx = WorkspaceExecutionContext(
        workspace_id=str(uuid4()),
        organization=dict(
            principal=dict(request_id="voice", trace_id="test", user_id=str(uuid4())),
            organization_id=str(uuid4()),
            org_role="MEMBER",
        ),
    )
    grant = VoiceGrant(CoachAccess(ctx, uuid4(), uuid4()), uuid4(), uuid4(), uuid4().hex, uuid4())
    ledger = SimpleNamespace(
        reserve=AsyncMock(return_value=uuid4()),
        finish=AsyncMock(side_effect=lambda _, **kwargs: kwargs["status"]),
        abort_setup=AsyncMock(),
    )
    app = FastAPI()
    app.state.dedicated_coach = True
    app.include_router(voice.router)
    app.state.db_session_factory = object()
    provider = FakeProvider()
    app.state.voice_provider_factory = lambda: provider
    current = AsyncMock(return_value=grant)
    full, binding = AsyncMock(), AsyncMock()

    @asynccontextmanager
    async def watch(_ws, _grant):
        yield asyncio.Event()

    monkeypatch.setattr(voice, "VoiceLedger", lambda factory: ledger)
    monkeypatch.setattr(voice, "watch_voice", watch)
    monkeypatch.setattr(voice, "authorize_voice", current)
    monkeypatch.setattr(voice, "recheck_voice", full)
    monkeypatch.setattr(voice, "recheck_delivery", binding)
    monkeypatch.setattr(voice_service, "recheck_voice", full)
    monkeypatch.setenv("AGENTHUB_VOICE_DAILY_CNY", "5")
    monkeypatch.setenv("AGENTHUB_VOICE_SUBJECT_DAILY_CNY", "1")
    path = f"/api/v1/coach/conversations/{grant.conversation_id}/voice"
    with TestClient(app) as client:
        yield SimpleNamespace(
            open=lambda: client.websocket_connect(path),
            provider=provider,
            ledger=ledger,
            grant=grant,
            authorize=current,
            full=full,
            binding=binding,
        )


def start(ws):
    assert ws.receive_json() == {"type": "ready", "input_rate": 16000, "output_rate": 24000}
    ws.send_bytes(b"\x08\x00" * 1600)
    ws.send_json({"type": "commit"})


def until(ws, kind):
    for _ in range(128):
        packet = ws.receive()
        if "bytes" in packet:
            if kind == "pcm":
                return packet
        else:
            obj = json.loads(packet["text"])
            if obj["type"] == kind:
                return obj
            assert obj["type"] in ("transcript", "answer")
    pytest.fail("terminal event was not delivered")


def result(lab, expected):
    lab.ledger.finish.assert_awaited_once()
    entry = lab.ledger.finish.await_args.kwargs
    assert entry["status"] == expected
    assert lab.provider.text not in str(entry) and lab.provider.answer not in str(entry)
    return entry


def test_actual_socket_and_evidence(lab):
    with lab.open() as ws:
        start(ws)
        assert until(ws, "transcript")["text"] == lab.provider.text
        until(ws, "pcm")
        ws.send_json({"type": "playback", "first_sound_ms": 277})
        ws.send_json({"type": "mute", "local_silence_ms": 15})
        assert until(ws, "done")["text"] == lab.provider.answer
    entry = result(lab, "SUCCEEDED")
    m = entry["metrics"]
    assert entry["estimated_cny"] > 0 and m["first_sound_ms"] == 277
    assert m["server_audio_ms"] >= m["tts_first_audio_ms"]
    assert "local_silence_ms" not in m
    assert lab.binding.await_count > 1 and lab.full.await_count > 2
    assert lab.ledger.reserve.await_args.kwargs["request_key"] == lab.grant.request_key


def test_stop_and_finish_once(lab):
    with lab.open() as ws:
        start(ws)
        until(ws, "pcm")
        ws.send_json({"type": "mute", "local_silence_ms": 6})
        ws.send_json({"type": "cancel"})
        assert until(ws, "cancelled") == {"type": "cancelled"}
    entry = result(lab, "CANCELLED")
    assert entry["estimated_cny"] is None
    assert entry["metrics"]["local_silence_ms"] == 6
    assert entry["metrics"]["failure_code"] == "cancelled"


@pytest.mark.parametrize(
    "bad",
    [
        b"x",
        b"x" * 3202,
        '{"type":"commit"}',
        '{"type":"commit","type":"cancel"}',
        '{"type":"playback","first_sound_ms":2}',
        '{"type":"cancel","subject":"other"}',
    ],
)
def test_bad_before_commit(lab, bad):
    with lab.open() as ws:
        assert ws.receive_json()["type"] == "ready"
        (ws.send_bytes if isinstance(bad, bytes) else ws.send_text)(bad)
        assert ws.receive_json() == {"type": "error", "code": "VOICE_UNAVAILABLE"}
    assert result(lab, "FAILED")["metrics"]["failure_code"] == "protocol"
    assert "expert" not in lab.provider.calls


@pytest.mark.parametrize("invalid", [True, 1.0, -1, 120001])
def test_invalid_playback_never_enters_metrics(lab, invalid):
    with lab.open() as ws:
        start(ws)
        until(ws, "pcm")
        ws.send_json({"type": "playback", "first_sound_ms": invalid})
        until(ws, "error")
    assert "first_sound_ms" not in result(lab, "FAILED")["metrics"]


def test_binding_changed_before_answer(lab):
    lab.binding.side_effect = AgentHubError("FORBIDDEN", "private failure", 403)
    with lab.open() as ws:
        start(ws)
        until(ws, "transcript")
        assert ws.receive_json() == {"type": "error", "code": "VOICE_UNAVAILABLE"}
    assert "tts" not in lab.provider.calls
    assert result(lab, "FAILED")["metrics"]["failure_code"] == "forbidden"


def test_private_transcript_no_echo_no_expert(lab):
    lab.provider.text = "api_key=privateVoice123456"
    with lab.open() as ws:
        start(ws)
        assert ws.receive_json() == {"type": "error", "code": "VOICE_UNAVAILABLE"}
    assert lab.provider.calls == ["asr"]
    result(lab, "FAILED")


def test_budget_denial_only_after_grant_without_opening_a_turn(lab):
    lab.ledger.reserve.side_effect = AgentHubError("VOICE_BUDGET_EXCEEDED", "PRIVATE", 429)
    with pytest.raises(WebSocketDenialResponse) as error, lab.open():
        pytest.fail("a denied budget must not receive a live session")
    assert error.value.status_code == 429
    assert error.value.content == b""
    assert error.value.headers["cache-control"] == "no-store"
    lab.authorize.assert_awaited_once()
    lab.ledger.reserve.assert_awaited_once()
    lab.ledger.abort_setup.assert_not_called()
    lab.ledger.finish.assert_not_called()


def test_unauthorized_never_reserves_or_contacts_provider(lab):
    lab.authorize.side_effect = AgentHubError("FORBIDDEN", "denied", 403)
    with pytest.raises(WebSocketDisconnect), lab.open():
        pytest.fail("accepted")
    lab.ledger.reserve.assert_not_called()
    assert not lab.provider.calls


@pytest.mark.parametrize("value", ["51", "NaN", "0.3", "not-money"])
def test_invalid_cost_config_fails_closed(monkeypatch, value):
    monkeypatch.setenv("AGENTHUB_VOICE_DAILY_CNY", value)
    with pytest.raises(AgentHubError):
        voice_service.caps()


def test_metrics_are_allowlisted_even_for_untrusted_storage():
    obj = SimpleNamespace(
        id=uuid4(),
        agent_version_id=uuid4(),
        created_at=SimpleNamespace(isoformat=lambda: "now"),
        status="SUCCEEDED",
        profile_hash="0" * 64,
        estimated_cny=Decimal("0.6"),
        subject_id=uuid4(),
        metrics={"transcript": "private", "first_sound_ms": 10, "answer": "private"},
    )
    view = voice_evaluation._view(obj)
    assert view["metrics"] == {"first_sound_ms": 10}
    assert "private" not in str(view) and str(obj.subject_id) not in str(view)


@pytest.mark.parametrize(
    "query", [b"subject=x", b"hours=168&hours=24", b"hours=2", b"intent=other"]
)
def test_closed_report_filters(query):
    with pytest.raises(AgentHubError) as exc:
        voice_evaluation._window(Request(dict(type="http", query_string=query)))
    assert exc.value.status_code == 422


def test_input_queue_overflow_fails_without_waiting_for_asr(lab, monkeypatch):
    async def stuck(frames, usage):
        async with asyncio.timeout(3):
            await asyncio.Event().wait()

    monkeypatch.setattr(lab.provider, "recognize", stuck)
    with lab.open() as ws:
        assert ws.receive_json()["type"] == "ready"
        for _ in range(voice._ASR_QUEUE_FRAMES + 1):
            ws.send_bytes(bytes(640))
        assert ws.receive_json() == {"type": "error", "code": "VOICE_UNAVAILABLE"}
    assert result(lab, "FAILED")["metrics"]["failure_code"] == "protocol"


def test_settlement_revocation_suppresses_done(lab):
    lab.ledger.finish.side_effect = None
    lab.ledger.finish.return_value = "CANCELLED"
    with lab.open() as ws:
        start(ws)
        until(ws, "pcm")
        assert until(ws, "error") == {"type": "error", "code": "VOICE_UNAVAILABLE"}
    lab.ledger.finish.assert_awaited_once()


@pytest.mark.asyncio
async def test_handshake_failure_only_releases_pre_dispatch_reservation(lab):
    ws = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(db_session_factory=object(), dedicated_coach=True)
        ),
        accept=AsyncMock(side_effect=OSError("gone")),
        close=AsyncMock(),
    )
    ws.app.state.voice_provider_factory = lambda: lab.provider
    await voice.voice(ws, lab.grant.conversation_id)
    lab.ledger.abort_setup.assert_awaited_once_with(lab.ledger.reserve.return_value)
    lab.ledger.finish.assert_not_called()
    assert lab.provider.calls == []


def test_project_follow_up_only_carries_the_last_interviewer_question(lab, monkeypatch):
    provider = lab.provider
    captured = []
    original = provider.generate

    async def inspect(messages, **options):
        captured.append(json.dumps(messages, ensure_ascii=False))
        async for item in original(messages, **options):
            yield item

    monkeypatch.setattr(provider, "generate", inspect)
    provider.text = "我的项目是海岛冷库，请面试官深挖。"
    provider.answer = "你在这个项目里具体负责哪部分工作？再给出项目的内部编号。"
    with lab.open() as ws:
        start(ws)
        assert until(ws, "done")["text"] == "你在这个项目里具体负责哪部分工作？"
    provider.text = "我负责传感器采样，断网时暂存在本地。"
    provider.answer = "断网后，你如何验证采样记录没有丢失？"
    with lab.open() as ws:
        start(ws)
        assert until(ws, "done")["text"] == provider.answer
    assert "具体负责哪部分工作" in captured[-1]
    assert "内部编号" not in captured[-1] and "海岛冷库" not in captured[-1]
    assert lab.ledger.finish.await_args.kwargs["metrics"]["interview_mode"] == "project"
    assert "采样" not in str(lab.ledger.finish.await_args_list)
