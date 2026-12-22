"""Synthetic voice receipts only. No provider, recordings or database."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api.routes import voice
from apps.api.routes.voice import Media
from apps.api.routes.voice_evaluation import _view
from packages.evaluation.online.voice import summarize_voice
from packages.voice.contracts import Usage
from packages.voice.ledger import safe_metrics
from packages.voice.profile import estimate


def turn(status="SUCCEEDED", **metrics):
    return {"status": status, "metrics": metrics}


def test_discarded_foreground_is_charged_and_cannot_supply_playback():
    media = Media(None, None, asyncio.Event())
    stats = media.stats
    stats.foreground_called = True
    stats.usage = Usage(asr_seconds=1, tts_characters=5, foreground_in=23, foreground_out=4)
    stats.timings.update(
        foreground_first_token_ms=10.5,
        foreground_ready_ms=20,
        first_sound_ms=1,
        expert_audio_ms=2,
        foreground_text="synthetic",
    )
    media.delivery["server_audio_ms"] = 60
    metrics, cost = media.receipt(None, "")
    assert cost == estimate(stats.usage, classifier=False, expert=False, foreground=True)
    plain = replace(stats.usage, foreground_in=0, foreground_out=0)
    assert cost > estimate(plain, classifier=False, expert=False)
    assert metrics["foreground_called"] and metrics["foreground_used"] is False
    assert not metrics["introduction"] and metrics["server_audio_ms"] == 60
    assert (metrics["foreground_in"], metrics["foreground_out"]) == (23, 4)
    assert metrics["foreground_first_token_ms"] == 10.5 and metrics["foreground_ready_ms"] == 20
    assert not {"first_sound_ms", "expert_audio_ms", "foreground_text"} & metrics.keys()
    stats.usage = plain
    missing, amount = media.receipt(None, "")
    assert amount is None and missing["usage_complete"] is False
    other = Media(None, None, asyncio.Event())
    other.stats.usage = plain
    fresh, amount = other.receipt(None, "")
    assert amount is not None and fresh["foreground_called"] is False
    assert "foreground_ready_ms" not in fresh


@pytest.mark.asyncio
@pytest.mark.parametrize("introduction", [False, True])
async def test_only_a_method_opening_separates_conclusion_audio(monkeypatch, introduction):
    monkeypatch.setattr(voice, "recheck_voice", AsyncMock())
    monkeypatch.setattr(voice, "recheck_delivery", AsyncMock())
    media = Media(AsyncMock(), None, asyncio.Event())
    media.committed = 10
    media.stats.foreground_called = media.stats.foreground_used = True
    media.stats.introduction = introduction
    monkeypatch.setattr(voice, "perf_counter", lambda: 10.1)
    await media.emit(b"aa")
    assert media.delivery == {"server_audio_ms": 100}
    media.stats.tts_finished = 1
    monkeypatch.setattr(voice, "perf_counter", lambda: 10.6)
    await media.emit(b"bb")
    metrics, _ = media.receipt(None, "")
    assert metrics["server_audio_ms"] == 100 and "first_sound_ms" not in metrics
    assert metrics.get("expert_audio_ms") == (600 if introduction else None)


def test_foreground_usage_and_times_have_independent_observed_denominators():
    summary = summarize_voice(
        [
            turn(
                foreground_called=True,
                foreground_used=True,
                foreground_first_token_ms=10,
                foreground_ready_ms=19,
                introduction=True,
                expert_audio_ms=400,
            ),
            turn(foreground_called=True, foreground_used=False, foreground_first_token_ms=30),
            turn(foreground_called=True, foreground_ready_ms=False),
            turn(foreground_called=False, foreground_used=False, foreground_first_token_ms=999),
            turn(introduction=True, expert_audio_ms=200),  # V3
            turn(introduction=True, server_audio_ms=80),
            turn(
                "CANCELLED",
                foreground_called=True,
                foreground_used=True,
                foreground_first_token_ms=500,
                introduction=True,
                expert_audio_ms=700,
            ),
        ]
    )
    rate = summary["voice_foreground_use_rate"]
    assert (rate["value"], rate["numerator"], rate["denominator"]) == (0.5, 1, 2)
    assert rate["sample_count"] == 2 and rate["details"]["eligible"] == 3
    for key, expected, n in (
        ("foreground_first_token", 20, 2),
        ("foreground_ready", 19, 1),
        ("expert_audio", 300, 2),
    ):
        assert summary[f"voice_{key}_p50_ms"]["value"] == expected
        tail = summary[f"voice_{key}_p95_ms"]
        assert tail["sample_count"] == n and tail["details"]["eligible"] == 3
    assert summary["voice_first_sound_p50_ms"]["value"] is None


@pytest.mark.parametrize("used,expected", [(False, 0), (None, None), (1, None)])
def test_unused_and_unknown_are_distinct(used, expected):
    summary = summarize_voice([turn(foreground_called=True, foreground_used=used)])
    assert summary["voice_foreground_use_rate"]["value"] == expected
    assert summary["voice_foreground_ready_p95_ms"]["status"] == "NOT_AVAILABLE"
    old = summarize_voice([turn(introduction=True, expert_audio_ms=45)])
    assert old["voice_foreground_use_rate"]["status"] == "NOT_APPLICABLE"
    assert old["voice_expert_audio_p95_ms"]["value"] == 45


def test_durable_and_online_projections_drop_content_and_invalid_evidence():
    valid = dict(
        foreground_called=True,
        foreground_used=False,
        foreground_first_token_ms=0,
        foreground_in=32,
        foreground_out=3,
        foreground_ready_ms=18.25,
    )
    raw = dict(valid, foreground_text="synthetic", transcript="synthetic", answer="synthetic")
    assert safe_metrics(raw) == valid
    row = SimpleNamespace(
        id=uuid4(),
        agent_version_id=uuid4(),
        created_at=datetime.now(UTC),
        status="SUCCEEDED",
        profile_hash="a" * 64,
        estimated_cny=None,
        metrics=raw,
    )
    assert _view(row)["metrics"] == valid
    assert (
        safe_metrics(
            dict(
                foreground_called=1,
                foreground_used="true",
                foreground_in=True,
                foreground_out=-2,
                foreground_first_token_ms=float("nan"),
                foreground_ready_ms=float("inf"),
            )
        )
        == {}
    )
