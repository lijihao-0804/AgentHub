"""Legacy evaluator compatibility adapter (V2-3d).

Maps the existing per-category deterministic evaluators to a versioned LEGACY profile so old
results keep their exact meaning. Must reproduce `metrics.evaluate_*` outputs unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from packages.evaluation import metrics as m
from packages.evaluation.scoring.registry import validate_profile_config

_CATEGORY_EVALUATORS = {
    "KNOWLEDGE_QA": m.evaluate_knowledge_qa,
    "RETRIEVAL": m.evaluate_retrieval,
    "TOOL": m.evaluate_tool,
    "APPROVAL": m.evaluate_approval,
    "MULTI_STEP": m.evaluate_multi_step,
    "NO_ANSWER": m.evaluate_no_answer,
    "FAILURE": m.evaluate_failure,
    "INTERACTIVE": m.evaluate_interactive,
    "PREFIX": m.evaluate_prefix_regression,
    "CASE": m.evaluate_case,
    "FAITHFULNESS": m.evaluate_faithfulness,
    "ANSWER_QUALITY": m.evaluate_answer_quality,
}


def evaluate_legacy_category(
    category: str, expected: Mapping[str, Any], observation: Mapping[str, Any]
) -> dict[str, Any]:
    """Return the exact legacy metric dict for a category (compatibility contract)."""
    evaluator = _CATEGORY_EVALUATORS.get(category)
    if evaluator is None:
        raise ValueError(f"UNKNOWN_CATEGORY:{category}")
    return evaluator(expected, observation)


def legacy_profile_config(category: str) -> dict[str, Any]:
    return validate_profile_config(
        {
            "scorers": [
                {
                    "id": f"legacy:{category}",
                    "type": "LEGACY_EVALUATOR",
                    "role": "REQUIRED",
                    "version": "legacy-v1",
                }
            ],
            "quality_weights": {},
        }
    )
