from types import SimpleNamespace

import pytest

from packages.evaluation.online.voice import summarize_voice
from packages.evaluation.voice_metrics import KEY, voice_metrics
from packages.voice.ledger import safe_metrics


def turn(status="SUCCEEDED", **metrics):
    return {"status": status, "metrics": {"introduction": True, **metrics}}


def test_handoff_pairs_server_deliveries_before_ranking():
    first = safe_metrics(
        dict(
            introduction=True,
            foreground_used=True,
            server_audio_ms=840,
            expert_audio_ms=2073,
            first_sound_ms=1100,
            local_silence_ms=20,
            transcript="private",
        )
    )
    summary = summarize_voice(
        [
            turn(**first),
            turn(server_audio_ms=1500, expert_audio_ms=1600),  # V3 opening
            turn(server_audio_ms=500),
            turn(expert_audio_ms=900),
            turn("CANCELLED", server_audio_ms=0, expert_audio_ms=9000),
            turn("FAILED", server_audio_ms=0, expert_audio_ms=9000),
            turn("UNKNOWN_OUTCOME", server_audio_ms=0, expert_audio_ms=9000),
            turn(introduction=False, server_audio_ms=0, expert_audio_ms=9000),
            turn(introduction=1, server_audio_ms=0, expert_audio_ms=9000),
        ]
    )
    assert "private" not in str(summary)
    for rank, expected in ((50, 666.5), (95, 1176.35)):
        metric = summary[f"voice_expert_handoff_p{rank}_ms"]
        assert metric["value"] == pytest.approx(expected)
        assert metric["sample_count"] == 2
        assert metric["denominator"] is None
        assert metric["details"] == {
            "eligible": 4,
            "start": "server_audio_ms",
            "stop": "expert_audio_ms",
        }


@pytest.mark.parametrize(
    "start,stop",
    [(False, 1), (0, True), ("0", 1), (-1, 0), (2, 1), (0, 120001), (float("nan"), float("inf"))],
)
def test_invalid_marks_do_not_supply_zero(start, stop):
    metric = summarize_voice([turn(server_audio_ms=start, expert_audio_ms=stop)])[
        "voice_expert_handoff_p95_ms"
    ]
    assert metric["status"] == "NOT_AVAILABLE"
    assert metric["value"] is None and metric["sample_count"] == 0
    assert metric["details"]["eligible"] == 1


def test_equal_marks_are_observed_and_empty_windows_keep_their_contract():
    key = "voice_expert_handoff_p50_ms"
    assert key not in summarize_voice([])
    assert key not in summarize_voice([], include_empty_v2=True)
    assert summarize_voice([turn(introduction=False)])[key]["status"] == "NOT_APPLICABLE"
    metric = summarize_voice([turn(server_audio_ms=120000, expert_audio_ms=120000)])[key]
    assert metric["value"] == 0 and metric["sample_count"] == 1


def test_sealed_receipts_cannot_inject_online_timing():
    target = {"intent": "tech", "pcm_sha256": "a" * 64}
    item = SimpleNamespace(expected={KEY: target})
    valid = dict(target, completed=True, server_audio_ms=100)
    injected = dict(valid, introduction=True, expert_audio_ms=200)
    metrics = voice_metrics(
        [(SimpleNamespace(observation={KEY: v}), item, None) for v in (valid, injected)]
    )
    assert metrics["voice_receipt_coverage"].value == 0.5
    assert "voice_expert_handoff_p50_ms" not in metrics
