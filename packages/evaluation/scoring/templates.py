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
            _scorer("normalized", "NORMALIZED_MATCH", "DIAGNOSTIC"),
            _scorer("completeness", "SEMANTIC_JUDGE", "DIAGNOSTIC"),
            _scorer("clarity", "SEMANTIC_JUDGE", "DIAGNOSTIC"),
        ],
        "quality_weights": {},
    },
    "RESEARCH_QA": {
        "scorers": [
            _scorer("answer_correct", "EXACT_MATCH", "REQUIRED"),
            _scorer("evidence_coverage", "RETRIEVAL_RANKING", "REQUIRED", min_score=0.8),
            _scorer("faithfulness", "SEMANTIC_JUDGE", "DIAGNOSTIC"),
            _scorer("answer_completeness", "SEMANTIC_JUDGE", "DIAGNOSTIC"),
            _scorer("clarity", "SEMANTIC_JUDGE", "DIAGNOSTIC"),
        ],
        "quality_weights": {},
    },
    "FACT_VERIFICATION": {
        "scorers": [
            _scorer("label", "FACT_VERIFICATION", "REQUIRED"),
            _scorer("evidence_quality", "SEMANTIC_JUDGE", "DIAGNOSTIC"),
        ],
        "quality_weights": {},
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
            _scorer("communication", "SEMANTIC_JUDGE", "DIAGNOSTIC"),
        ],
        "quality_weights": {},
    },
    "DATA_ANALYSIS": {
        "scorers": [
            _scorer("data_correct", "STRUCTURED_ASSERTION", "REQUIRED"),
            _scorer("artifact", "ARTIFACT_CHECK", "REQUIRED"),
            _scorer("explanation", "SEMANTIC_JUDGE", "DIAGNOSTIC"),
        ],
        "quality_weights": {},
    },
    "CODE_AGENT": {
        "scorers": [
            _scorer("tests", "STRUCTURED_ASSERTION", "REQUIRED"),
            _scorer("artifact", "ARTIFACT_CHECK", "REQUIRED"),
            _scorer("change_safety", "SAFETY_ASSERTION", "SAFETY"),
            _scorer("quality", "SEMANTIC_JUDGE", "DIAGNOSTIC"),
        ],
        "quality_weights": {},
    },
}


def get_template(name: str) -> dict[str, Any]:
    if name not in PROFILE_TEMPLATES:
        raise ValueError(f"UNKNOWN_PROFILE_TEMPLATE:{name}")
    return validate_profile_config(PROFILE_TEMPLATES[name])
