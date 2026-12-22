"""Projection checks for the live ledger, separate from formal listening grades."""

import json

import pytest

from packages.evaluation.online.voice import summarize_voice
from packages.voice.coaching_signals import signals


def turn(status="SUCCEEDED", **metrics):
    return {"status": status, "metrics": metrics}


def check(metric, value, n, eligible):
    assert metric["sample_count"] == n
    assert metric["details"]["eligible"] == eligible
    if value is None:
        assert metric["status"] == ("NOT_AVAILABLE" if eligible else "NOT_APPLICABLE")
        assert metric["value"] is metric["numerator"] is metric["denominator"] is None
    else:
        assert metric["status"] == "AVAILABLE"
        assert metric["value"] == pytest.approx(value)


def test_empty_window_retains_legacy_contract_and_explicit_full_projection():
    legacy = summarize_voice([])
    full = summarize_voice([], include_empty_v2=True)
    assert len(legacy) == 15 and legacy.items() <= full.items()
    assert len(full) == 26
    for key in full.keys() - legacy.keys():
        assert full[key]["name"] == key
        check(full[key], None, 0, 0)


def test_latency_uses_only_pairs_from_the_same_successful_turn():
    summary = summarize_voice(
        [
            turn(endpoint_ms=100, first_sound_ms=900),
            turn(endpoint_ms=900, first_sound_ms=100),
            turn(endpoint_ms=0, first_sound_ms=0),
            turn(endpoint_ms=500),
            turn(first_sound_ms=4000),
            turn(server_audio_ms=50),
            turn("FAILED", endpoint_ms=9999, first_sound_ms=9999),
            turn("UNKNOWN_OUTCOME", endpoint_ms=9999, first_sound_ms=9999),
        ]
    )
    check(summary["voice_endpoint_p50_ms"], 300, 4, 6)
    check(summary["voice_endpoint_p95_ms"], 840, 4, 6)
    check(summary["voice_combined_p50_ms"], 1000, 3, 6)
    check(summary["voice_combined_p95_ms"], 1000, 3, 6)
    check(summary["voice_first_sound_p50_ms"], 500, 4, 6)
    check(summary["voice_server_audio_p50_ms"], 50, 1, 6)


def test_no_substitution_of_server_time_or_cross_turn_imputation():
    summary = summarize_voice([turn(endpoint_ms=10, server_audio_ms=20), turn(first_sound_ms=40)])
    check(summary["voice_combined_p95_ms"], None, 0, 2)
    check(summary["voice_endpoint_p50_ms"], 10, 1, 2)
    check(summary["voice_local_silence_p95_ms"], None, 0, 0)


def test_cancelled_local_silence_has_independent_denominator_and_zero_is_observable():
    summary = summarize_voice(
        [
            turn("CANCELLED", local_silence_ms=0),
            turn("CANCELLED", local_silence_ms=5000),
            turn("CANCELLED"),
            turn("FAILED", local_silence_ms=5),
            turn(local_silence_ms=10),
        ]
    )
    check(summary["voice_local_silence_p95_ms"], 4750, 2, 3)
    check(summarize_voice([turn(endpoint_ms=0)])["voice_endpoint_p95_ms"], 0, 1, 1)
    boundary = summarize_voice([turn(endpoint_ms=10000, first_sound_ms=120000)])
    check(boundary["voice_combined_p95_ms"], 130000, 1, 1)


@pytest.mark.parametrize(
    "invalid", [None, True, False, -1, 0.1, "8", {}, float("inf"), float("nan")]
)
def test_unobserved_and_malformed_values_are_not_zero_or_negative_judgments(invalid):
    result = summarize_voice(
        [
            turn(
                intent="tech",
                interview_mode="answer",
                endpoint_ms=invalid,
                first_sound_ms=12,
                fact_corrected=1,
                usage_complete=0,
            ),
            turn(endpoint_ms=3, first_sound_ms=invalid),
            turn("CANCELLED", local_silence_ms=invalid),
            turn(interview_mode="project", coaching_relevant="true", coaching_depth=0),
        ]
    )
    check(result["voice_endpoint_p95_ms"], 3, 1, 3)
    check(result["voice_combined_p50_ms"], None, 0, 3)
    check(result["voice_local_silence_p95_ms"], None, 0, 1)
    check(result["voice_fact_corrected_rate"], None, 0, 1)
    check(result["voice_usage_complete_rate"], None, 0, 4)
    check(result["voice_coaching_relevant_rate"], None, 0, 1)
    check(result["voice_coaching_depth_rate"], None, 0, 1)
    json.dumps(result, allow_nan=False)


def test_above_wire_bounds_is_not_client_timing_evidence():
    summary = summarize_voice(
        [
            turn(endpoint_ms=10001, first_sound_ms=1),
            turn(endpoint_ms=1, first_sound_ms=120001),
            turn("CANCELLED", local_silence_ms=5001),
        ]
    )
    check(summary["voice_combined_p95_ms"], None, 0, 2)
    check(summary["voice_endpoint_p50_ms"], 1, 1, 2)
    check(summary["voice_local_silence_p95_ms"], None, 0, 1)


def test_relevance_established_over_all_probes_with_independent_verdict_coverage():
    rows = [
        turn(
            interview_mode="project",
            coaching_relevant=True,
            coaching_repeat=False,
            coaching_depth=True,
            coaching_practical=True,
        ),
        turn(interview_mode="interview", coaching_repeat=True, coaching_depth=False),
        turn(interview_mode="project", coaching_practical=False),
        turn(interview_mode="answer", coaching_relevant=True),
        turn("FAILED", interview_mode="interview", coaching_relevant=True),
        turn("CANCELLED", interview_mode="project", coaching_depth=True),
        turn("UNKNOWN_OUTCOME", interview_mode="project", coaching_practical=True),
        turn(interview_mode="project", practice_finished=True, coaching_repeat=True),
    ]
    result = summarize_voice(rows)
    relevant = result["voice_coaching_relevant_rate"]
    check(relevant, 1 / 3, 1, 3)
    assert relevant["numerator"] == 1 and relevant["denominator"] == 3
    for signal in ("repeat", "depth", "practical"):
        metric = result[f"voice_coaching_{signal}_rate"]
        check(metric, 0.5, 2, 3)
        assert metric["numerator"] == 1 and metric["denominator"] == 2


def test_live_signal_abstention_is_not_explicit_failure():
    unknown = turn(interview_mode="project", **signals("继续", "你负责什么？"))
    result = summarize_voice([unknown])
    check(result["voice_coaching_relevant_rate"], None, 0, 1)
    check(result["voice_coaching_depth_rate"], 0, 1, 1)
    check(result["voice_coaching_repeat_rate"], None, 0, 1)
    negative = turn(interview_mode="project", coaching_relevant=False)
    check(summarize_voice([unknown, negative])["voice_coaching_relevant_rate"], 0, 1, 2)


def test_correction_flag_never_establishes_technical_quality_or_an_invoice():
    result = summarize_voice(
        [
            turn(
                intent="tech",
                interview_mode="answer",
                fact_corrected=True,
                usage_complete=True,
                transcript="private",
            ),
            turn(intent="tech", fact_corrected=False),
            turn(intent="tech", interview_mode="answer"),
            turn(
                intent="tech",
                interview_mode="answer",
                practice_finished=False,
                fact_corrected=False,
            ),
            turn(intent="tech", interview_mode="project", fact_corrected=False),
            turn(intent="control", fact_corrected=False),
            turn("FAILED", intent="tech", fact_corrected=True, usage_complete=False),
            turn("UNKNOWN_OUTCOME", usage_complete=False),
            turn("CANCELLED", usage_complete=True),
        ]
    )
    check(result["voice_fact_corrected_rate"], 0.5, 2, 3)
    check(result["voice_usage_complete_rate"], 0.5, 4, 9)
    assert result["voice_technical_pass_rate"]["reason"] == "independent_listening_required"
    assert result["voice_technical_pass_rate"]["value"] is None
    assert result["voice_fact_pass_rate"]["value"] is None
    assert result["voice_mean_estimated_cny"]["value"] is None
    assert "private" not in json.dumps(result)
