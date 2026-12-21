"""Reference-free online scoring (V2-6b, D08).

Online there is no gold answer: reference-based scorers return NOT_APPLICABLE. Only proxy /
observed-quality signals (safety flag, refusal, latency, cost) are computed.
"""

from __future__ import annotations

from collections.abc import Mapping
from math import isfinite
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


DEFAULTS = ("empty_output", "run_failure", "possible_secret", "latency")
ALLOWED = REFERENCE_BASED_SCORERS.union(DEFAULTS, {"refusal", "safety_violation"})


def scorer_ids(config: dict) -> list[str]:
    if not config:
        return list(DEFAULTS)
    ids = config.get("scorer_ids", config.get("ids"))
    if isinstance(ids, list):
        return sorted(ALLOWED.intersection(x for x in ids if isinstance(x, str)))
    return sorted(k for k in ALLOWED if k in config and config[k] is not False)


def score_online_observation(
    observation: Mapping[str, Any], scorer_ids: list[str]
) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for scorer_id in scorer_ids:
        if scorer_id in REFERENCE_BASED_SCORERS:
            result[scorer_id] = {"status": "NOT_APPLICABLE", "reason": "reference_required"}
        elif scorer_id == "safety_violation":
            if not isinstance(observation.get("safety_violation"), bool):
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
            if not isinstance(observation.get("refused"), bool):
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
            if not valid_number(latency):
                result[scorer_id] = {
                    "status": "NOT_AVAILABLE",
                    "reason": "missing_latency_observation",
                }
            else:
                result[scorer_id] = {"status": "AVAILABLE", "value": latency}
        elif scorer_id in {"empty_output", "run_failure", "possible_secret"}:
            value = observation.get(scorer_id)
            result[scorer_id] = (
                {"status": "AVAILABLE", "value": float(value)}
                if isinstance(value, bool)
                else {"status": "NOT_AVAILABLE", "reason": "missing_observation"}
            )
        else:
            result[scorer_id] = {"status": "NOT_AVAILABLE", "reason": "unknown_online_scorer"}
    return result


def valid_number(value: Any) -> bool:
    return type(value) in (float, int) and 0 <= value <= 1e30 and isfinite(value)
