"""V2-3 scoring: scorer registry validation + reducer hard/soft separation."""

from __future__ import annotations

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring import (
    FAIL,
    INCONCLUSIVE,
    PASS,
    ScoreOutcome,
    profile_config_hash,
    reduce_profile,
    validate_profile_config,
    validate_scorer_spec,
)


def test_validate_scorer_spec_rejects_unknown_type_and_role() -> None:
    with pytest.raises(AgentHubError):
        validate_scorer_spec({"id": "a", "type": "MAGIC", "role": "REQUIRED"})
    with pytest.raises(AgentHubError):
        validate_scorer_spec({"id": "a", "type": "EXACT_MATCH", "role": "BOSS"})


def test_profile_config_hash_stable() -> None:
    config = {
        "scorers": [
            {"id": "correct", "type": "EXACT_MATCH", "role": "REQUIRED"},
            {"id": "clarity", "type": "SEMANTIC_JUDGE", "role": "QUALITY"},
        ],
        "quality_weights": {"clarity": 1.0},
    }
    assert profile_config_hash(config) == profile_config_hash(dict(config))
    validate_profile_config(config)


def test_hard_failure_not_compensated_by_quality() -> None:
    result = reduce_profile(
        {
            "correct": ScoreOutcome(value=0, status=FAIL, role="REQUIRED"),
            "clarity": ScoreOutcome(value=1.0, status=PASS, role="QUALITY", weight=1.0),
        }
    )
    assert result.status == FAIL
    assert result.task_success == FAIL
    assert result.quality_score == 1.0


def test_missing_required_is_inconclusive() -> None:
    result = reduce_profile(
        {"correct": ScoreOutcome(value=None, status="NOT_AVAILABLE", role="REQUIRED")}
    )
    assert result.status == INCONCLUSIVE
    assert result.task_success == INCONCLUSIVE


def test_safety_fail_blocks_release_even_if_task_passes() -> None:
    result = reduce_profile(
        {
            "correct": ScoreOutcome(value=1, status=PASS, role="REQUIRED"),
            "no_leak": ScoreOutcome(value=0, status=FAIL, role="SAFETY"),
        }
    )
    assert result.status == FAIL
    assert result.safety_verdict == FAIL


def test_quality_weighted_and_missing_not_renormalized() -> None:
    result = reduce_profile(
        {
            "a": ScoreOutcome(value=1.0, status=PASS, role="QUALITY", weight=0.5),
            "b": ScoreOutcome(value=0.5, status=PASS, role="QUALITY", weight=0.5),
        }
    )
    assert result.quality_score == pytest.approx(0.75)
    missing = reduce_profile(
        {
            "a": ScoreOutcome(value=1.0, status=PASS, role="QUALITY", weight=0.5),
            "b": ScoreOutcome(value=None, status="NOT_AVAILABLE", role="QUALITY", weight=0.5),
        }
    )
    assert missing.quality_score is None
    assert missing.status == INCONCLUSIVE  # no task-completion basis, quality NA is not PASS


def test_quality_threshold_below_fails() -> None:
    result = reduce_profile(
        {
            "correct": ScoreOutcome(value=1, status=PASS, role="REQUIRED"),
            "clarity": ScoreOutcome(value=0.4, status=PASS, role="QUALITY", weight=1.0),
        },
        quality_threshold=0.8,
    )
    assert result.status == FAIL
