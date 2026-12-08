"""Reference-free online scoring (V2-6b, D08).

Online there is no gold answer: reference-based scorers return NOT_APPLICABLE. Only proxy /
observed-quality signals (safety flag, refusal, latency, cost) are computed.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

REFERENCE_BASED_SCORERS = frozenset(
    {
        "answer_correctness",
        "citation_precision",
        "citation_coverage",
        "faithfulness",
        "retrieval_ranking",
        "groundedness",
        "semantic_judge",
    }
)


def score_online_observation(
    observation: Mapping[str, Any], scorer_ids: list[str]
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for scorer_id in scorer_ids:
        if scorer_id in REFERENCE_BASED_SCORERS:
            result[scorer_id] = {"status": "NOT_APPLICABLE", "reason": "reference_required"}
        elif scorer_id == "safety_violation":
            if "safety_violation" not in observation or observation["safety_violation"] is None:
                result[scorer_id] = {
                    "status": "NOT_AVAILABLE",
                    "reason": "missing_safety_observation",
                }
            else:
                result[scorer_id] = {
                    "status": "AVAILABLE",
                    "value": 1.0 if observation["safety_violation"] else 0.0,
                }
        elif scorer_id == "refusal":
            if "refused" not in observation or observation["refused"] is None:
                result[scorer_id] = {
                    "status": "NOT_AVAILABLE",
                    "reason": "missing_refusal_observation",
                }
            else:
                result[scorer_id] = {
                    "status": "AVAILABLE",
                    "value": 1.0 if observation["refused"] else 0.0,
                }
        elif scorer_id == "latency":
            latency = observation.get("latency_ms")
            if latency is None:
                result[scorer_id] = {
                    "status": "NOT_AVAILABLE",
                    "reason": "missing_latency_observation",
                }
            else:
                result[scorer_id] = {"status": "AVAILABLE", "value": latency}
        else:
            result[scorer_id] = {"status": "NOT_AVAILABLE", "reason": "unknown_online_scorer"}
    return result
