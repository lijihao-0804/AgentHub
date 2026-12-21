"""EVAL-08 regression tests for scorer availability and built-in templates."""

from __future__ import annotations

from packages.evaluation.scoring.registry import (
    UNAVAILABLE_SCORER_TYPES,
    is_scorer_available,
    legacy_profile_config_hash,
    profile_config_hash,
)
from packages.evaluation.scoring.templates import PROFILE_TEMPLATES, get_template


def test_unavailable_scorers_are_explicitly_bounded_without_rejecting_identity() -> None:
    assert UNAVAILABLE_SCORER_TYPES == {
        "GROUNDEDNESS",
        "SEMANTIC_JUDGE",
        "PAIRWISE_JUDGE",
        "HUMAN_REVIEW",
    }
    for scorer_type in UNAVAILABLE_SCORER_TYPES:
        assert is_scorer_available(scorer_type) is False

    # An explicitly configured historical/profile identity still validates and hashes.
    config = {
        "scorers": [
            {"id": "correct", "type": "EXACT_MATCH", "role": "REQUIRED"},
            {"id": "clarity", "type": "SEMANTIC_JUDGE", "role": "QUALITY"},
        ],
        "quality_weights": {"clarity": 1.0},
    }
    assert profile_config_hash(config) == (
        "34fbf5e09fa4abe98c4ed503b3841e12b1b46bbf52847a0169e311fa8968c4a4"
    )
    assert legacy_profile_config_hash(config) == (
        "f92f42033cbc328cf8968026e62f591f45a25247a8e521809c51e7540480b0e6"
    )


def test_builtin_templates_contain_only_executable_scorers() -> None:
    for name in PROFILE_TEMPLATES:
        config = get_template(name)
        assert config["scorers"]
        assert all(
            is_scorer_available(scorer["type"], scorer["version"]) for scorer in config["scorers"]
        )
