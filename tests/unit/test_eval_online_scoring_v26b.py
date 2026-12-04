"""V2-6b unit: reference-free online scoring marks reference-based scorers NOT_APPLICABLE."""

from __future__ import annotations

from packages.evaluation.online.scoring import score_online_observation


def test_reference_based_scorers_not_applicable() -> None:
    result = score_online_observation(
        {"safety_violation": False, "refused": False, "latency_ms": 120.0},
        ["answer_correctness", "faithfulness", "safety_violation", "refusal", "latency"],
    )
    assert result["answer_correctness"]["status"] == "NOT_APPLICABLE"
    assert result["faithfulness"]["status"] == "NOT_APPLICABLE"
    assert result["safety_violation"] == {"status": "AVAILABLE", "value": 0.0}
    assert result["refusal"] == {"status": "AVAILABLE", "value": 0.0}
    assert result["latency"]["value"] == 120.0


def test_unknown_scorer_not_available() -> None:
    result = score_online_observation({}, ["mystery"])
    assert result["mystery"]["status"] == "NOT_AVAILABLE"
