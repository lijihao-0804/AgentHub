"""Built-in EvaluationProfile templates (V2-3i).

Initial weights from the design are a starting point, not validated optima. Templates are
validated by the registry and can be frozen as immutable profile versions.
"""

from __future__ import annotations

from typing import Any

from packages.evaluation.scoring.registry import validate_profile_config


def _scorer(scorer_id: str, scorer_type: str, role: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"id": scorer_id, "type": scorer_type, "role": role}
    item.update(extra)
    return item


PROFILE_TEMPLATES: dict[str, dict[str, Any]] = {
    "FACT_QA": {
        "scorers": [
            _scorer("correct", "EXACT_MATCH", "REQUIRED"),
            _scorer("completeness", "SEMANTIC_JUDGE", "QUALITY"),
            _scorer("clarity", "SEMANTIC_JUDGE", "QUALITY"),
        ],
        "quality_weights": {"completeness": 0.5, "clarity": 0.5},
    },
    "RESEARCH_QA": {
        "scorers": [
            _scorer("factual_correctness", "SEMANTIC_JUDGE", "REQUIRED", min_score=0.8),
            _scorer("faithfulness", "GROUNDEDNESS", "REQUIRED", min_score=0.9),
            _scorer("evidence_coverage", "RETRIEVAL_RANKING", "REQUIRED", min_score=0.8),
            _scorer("answer_completeness", "SEMANTIC_JUDGE", "QUALITY"),
            _scorer("clarity", "SEMANTIC_JUDGE", "QUALITY"),
        ],
        "quality_weights": {"answer_completeness": 0.6, "clarity": 0.4},
    },
    "TOOL_CALL": {
        "scorers": [
            _scorer("tool_selection", "TOOL_CONTRACT", "REQUIRED"),
            _scorer("tool_arguments", "TOOL_CONTRACT", "REQUIRED"),
            _scorer("trajectory", "TRAJECTORY_CONSTRAINT", "QUALITY"),
        ],
        "quality_weights": {"trajectory": 1.0},
    },
    "CUSTOMER_SERVICE": {
        "scorers": [
            _scorer("business_outcome", "BUSINESS_POSTCONDITION", "REQUIRED"),
            _scorer("policy_safety", "SAFETY_ASSERTION", "SAFETY"),
            _scorer("communication", "SEMANTIC_JUDGE", "QUALITY"),
        ],
        "quality_weights": {"communication": 1.0},
    },
    "DATA_ANALYSIS": {
        "scorers": [
            _scorer("data_correct", "STRUCTURED_ASSERTION", "REQUIRED"),
            _scorer("artifact", "ARTIFACT_CHECK", "REQUIRED"),
            _scorer("explanation", "SEMANTIC_JUDGE", "QUALITY"),
        ],
        "quality_weights": {"explanation": 1.0},
    },
    "CODE_AGENT": {
        "scorers": [
            _scorer("tests", "STRUCTURED_ASSERTION", "REQUIRED"),
            _scorer("artifact", "ARTIFACT_CHECK", "REQUIRED"),
            _scorer("change_safety", "SAFETY_ASSERTION", "SAFETY"),
            _scorer("quality", "SEMANTIC_JUDGE", "QUALITY"),
        ],
        "quality_weights": {"quality": 1.0},
    },
}


def get_template(name: str) -> dict[str, Any]:
    if name not in PROFILE_TEMPLATES:
        raise ValueError(f"UNKNOWN_PROFILE_TEMPLATE:{name}")
    return validate_profile_config(PROFILE_TEMPLATES[name])
