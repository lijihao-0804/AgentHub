"""Synthetic timeouts over the real voice route. No external provider or database."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from packages.voice import ledger
from packages.voice.contracts import VoiceError
from packages.voice.ledger import safe_metrics
from packages.voice.provider import _boundary
from tests.unit.test_voice_transport import lab as lab
from tests.unit.test_voice_transport import result, start, until

ERROR = {"type": "error", "code": "VOICE_UNAVAILABLE"}
STAGES = ("connect", "handshake", "asr", "generate", "tts", "close")


def _failed_turn(lab):
    with lab.open() as ws:
        start(ws)
        assert until(ws, "error") == ERROR
    entry = result(lab, "FAILED")
    assert entry["estimated_cny"] is None
    assert entry["metrics"]["usage_complete"] is False
    assert "PRIVATE" not in str(entry)
    lab.ledger.reserve.assert_awaited_once()
    lab.ledger.abort_setup.assert_not_awaited()
    return entry["metrics"]


@pytest.mark.parametrize("stage", STAGES)
def test_explicit_provider_timeout_is_classified_without_details(lab, stage):
    async def fail(frames, usage):
        # Deliver the actual provider boundary's code after the input commit.
        async for _ in frames:
            pass
        with _boundary(usage, f"voice_{stage}"):
            if stage == "generate":
                raise httpx.ReadTimeout("PRIVATE")
            raise TimeoutError("PRIVATE")

    lab.provider.recognize = fail
    metrics = _failed_turn(lab)
    assert metrics["failure_code"] == "timeout"
    assert metrics["failure_stage"] == stage
    assert f"voice_{stage}_timeout" not in str(metrics)
    assert safe_metrics(metrics)["failure_stage"] == stage


def test_tts_timeout_after_expert_usage_without_audio(lab):
    @asynccontextmanager
    async def speaker(usage):
        async def fail(text):
            lab.provider.calls.append("tts")
            with _boundary(usage, "voice_tts"):
                raise TimeoutError("PRIVATE")
            yield b""  # async generator contract

        yield fail

    lab.provider.speaker = speaker
    metrics = _failed_turn(lab)
    assert metrics["failure_code"] == "timeout" and metrics["failure_stage"] == "tts"
    assert metrics["expert_in"] > 0 and metrics["expert_out"] > 0
    assert metrics["output_bytes"] == 0 and "server_audio_ms" not in metrics
    assert lab.provider.calls == ["asr", "expert", "tts"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError("PRIVATE"), "timeout"),
        (VoiceError("voice_tts_disconnected"), "upstream"),
        (VoiceError("voice_generate_timeout PRIVATE"), "upstream"),
        (VoiceError("voice_unknown_timeout"), "upstream"),
        (VoiceError("PRIVATE_timeout"), "upstream"),
        (VoiceError("protocol"), "protocol"),
        (VoiceError(["voice_tts_timeout"]), "upstream"),
    ],
)
def test_no_stage_inference_from_unrecognized_errors(lab, error, expected):
    async def fail(frames, usage):
        async for _ in frames:
            pass
        raise error

    lab.provider.recognize = fail
    metrics = _failed_turn(lab)
    assert metrics["failure_code"] == expected
    assert "failure_stage" not in metrics


@pytest.mark.parametrize("stage", STAGES)
def test_stage_is_allowed_only_with_timeout_in_either_key_order(stage):
    pair = {"failure_stage": stage, "failure_code": "timeout"}
    assert safe_metrics(pair) == pair
    assert safe_metrics(dict(reversed(pair.items()))) == pair
    assert safe_metrics({"failure_stage": stage}) == {}
    for code in ("revoked", "cancelled", "protocol", "setup", "upstream", "PRIVATE"):
        assert "failure_stage" not in safe_metrics(dict(pair, failure_code=code))


@pytest.mark.parametrize(
    "stage",
    ["voice_tts_timeout", "tts\n", "TTS", "tts PRIVATE", "model", "", 1, True, None, ["asr"], {}],
)
def test_arbitrary_stage_and_detail_never_survive_ledger_projection(stage):
    raw = dict(failure_code="timeout", failure_stage=stage, error="PRIVATE", detail="PRIVATE")
    assert safe_metrics(raw) == {"failure_code": "timeout"}


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_settlement_keeps_stage_only_for_final_timeout(monkeypatch, revoked):
    now = datetime.now(UTC)
    amount = Decimal("0.60")
    day = SimpleNamespace(charged_cny=amount)
    key = SimpleNamespace(workspace_id=uuid4(), conversation_id=uuid4(), budget_day=now.date())
    turn = SimpleNamespace(
        status="RESERVED",
        expires_at=now + timedelta(minutes=1),
        reserved_cny=amount,
        charged_cny=amount,
        thread_id=uuid4(),
        subject_id=uuid4(),
    )
    binding = SimpleNamespace(
        thread_id=turn.thread_id, subject_id=turn.subject_id, revoked_at=now if revoked else None
    )
    key.subject_id = turn.subject_id

    @asynccontextmanager
    async def begin():
        yield SimpleNamespace(
            execute=AsyncMock(return_value=SimpleNamespace(one_or_none=lambda: key)),
            get=AsyncMock(return_value=binding),
            scalars=AsyncMock(return_value=SimpleNamespace(one=lambda: turn)),
            scalar=AsyncMock(return_value=now),
        )

    monkeypatch.setattr(ledger, "_lock_day", AsyncMock(return_value=day))
    store = ledger.VoiceLedger(SimpleNamespace(begin=begin))
    await store.finish(
        uuid4(),
        status="FAILED",
        estimated_cny=None,
        metrics={"failure_code": "timeout", "failure_stage": "tts", "detail": "PRIVATE"},
    )
    assert day.charged_cny == turn.charged_cny == amount
    assert turn.estimated_cny is None
    if revoked:
        assert turn.status == "CANCELLED" and turn.metrics == {"failure_code": "revoked"}
    else:
        assert turn.status == "FAILED"
        assert turn.metrics == {"failure_code": "timeout", "failure_stage": "tts"}
