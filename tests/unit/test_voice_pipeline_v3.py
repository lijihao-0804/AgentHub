"""Per-turn delays, not differences of marginal quantiles."""

import pytest

from packages.evaluation.online.voice import summarize_voice
from packages.voice.ledger import safe_metrics


def _row(status="SUCCEEDED", **metrics):
    return {"status": status, "metrics": safe_metrics(metrics)}


def test_separate_utterance_end_synthesis_and_playout():
    sample = _row(
        asr_final_ms=312.5,
        expert_first_token_ms=408,
        first_phrase_ms=810,
        tts_begin_ms=811,
        tts_first_audio_ms=1212,
        server_audio_ms=1220,
        first_sound_ms=1720,
        transcript="do not record",
    )
    assert "transcript" not in sample["metrics"]
    summary = summarize_voice([sample, _row("CANCELLED", first_phrase_ms=0, tts_begin_ms=5)])
    for component, duration in {
        "recognition": 312.5,
        "phrase_wait": 497.5,
        "speaker_wait": 1,
        "synthesis": 401,
        "relay_playout": 500,
    }.items():
        for rank in (50, 95):
            item = summary[f"voice_{component}_p{rank}_ms"]
            assert item["sample_count"] == item["details"]["eligible"] == 1
            assert item["value"] == duration


def test_no_cross_turn_or_negative_estimates():
    rows = [
        _row(server_audio_ms=300, first_sound_ms=400),
        _row(server_audio_ms=400, first_sound_ms=401),
        _row(server_audio_ms=90, first_sound_ms=10),
        _row(first_sound_ms=0, first_phrase_ms=2),
        _row(server_audio_ms=0, asr_final_ms=20),
        _row(first_phrase_ms=True, tts_begin_ms=0, tts_first_audio_ms=0),
        _row(first_phrase_ms=float("nan"), tts_begin_ms=1),
    ]
    m = summarize_voice(rows)
    assert m["voice_relay_playout_p95_ms"]["sample_count"] == 2
    assert m["voice_relay_playout_p95_ms"]["value"] == pytest.approx(95.05)
    assert m["voice_synthesis_p50_ms"]["value"] == 0
    assert m["voice_phrase_wait_p50_ms"]["value"] is None
    assert m["voice_speaker_wait_p50_ms"]["value"] is None
