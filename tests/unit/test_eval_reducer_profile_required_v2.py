"""Failure-first: reducer must respect frozen-profile required scorers (item 9)."""

from __future__ import annotations

from packages.evaluation.scoring.reducer import (
    FAIL,
    INCONCLUSIVE,
    PASS,
    ScoreOutcome,
    reduce_profile,
    reduce_profile_against_config,
)

PROFILE = {
    "scorers": [
        {"id": "correct", "role": "REQUIRED"},
        {"id": "safety", "role": "SAFETY"},
        {"id": "clarity", "role": "QUALITY"},
    ],
    "quality_weights": {"clarity": 1.0},
}


def test_empty_outcomes_never_pass() -> None:
    result = reduce_profile_against_config({}, PROFILE)
    assert result.status != PASS
    assert result.task_success == INCONCLUSIVE


def test_missing_required_scorer_not_pass() -> None:
    outcomes = {"safety": ScoreOutcome(value=0.0, status=PASS, role="SAFETY")}
    result = reduce_profile_against_config(outcomes, PROFILE)
    assert result.status != PASS
    assert any("correct" in reason for reason in result.reasons)


def test_all_present_can_pass() -> None:
    outcomes = {
        "correct": ScoreOutcome(value=1.0, status=PASS, role="REQUIRED"),
        "safety": ScoreOutcome(value=0.0, status=PASS, role="SAFETY"),
        "clarity": ScoreOutcome(value=0.9, status=PASS, role="QUALITY", weight=1.0),
    }
    result = reduce_profile_against_config(outcomes, PROFILE)
    assert result.status == PASS
    assert result.task_success == PASS


def test_quality_or_diagnostic_only_has_no_task_basis() -> None:
    result = reduce_profile(
        {
            "diag": ScoreOutcome(value=None, status=PASS, role="DIAGNOSTIC"),
            "quality": ScoreOutcome(value=0.9, status=PASS, role="QUALITY", weight=1.0),
        }
    )
    assert result.task_success == INCONCLUSIVE
    assert result.status != PASS
    assert "no_required_task_basis" in result.reasons


def test_quality_fail_is_valid_low_score_not_missing() -> None:
    result = reduce_profile(
        {
            "required": ScoreOutcome(value=1.0, status=PASS, role="REQUIRED"),
            "quality": ScoreOutcome(value=0.2, status=FAIL, role="QUALITY", weight=1.0),
        },
        quality_threshold=0.5,
    )
    assert result.quality_score == 0.2
    assert result.status == FAIL
    assert not any(reason.startswith("quality_missing") for reason in result.reasons)
