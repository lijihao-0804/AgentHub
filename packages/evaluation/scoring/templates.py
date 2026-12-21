"""Built-in EvaluationProfile templates (V2-3i).

Initial weights from the design are a starting point, not validated optima. Templates are
validated by the registry and can be frozen as immutable profile versions.
"""

from __future__ import annotations

from typing import Any

from packages.evaluation.judge import FrozenJudgeProfile
from packages.evaluation.scoring.registry import is_scorer_available, validate_profile_config


def _scorer(scorer_id: str, scorer_type: str, role: str, **extra: Any) -> dict[str, Any]:
    if not is_scorer_available(scorer_type, extra.get("version")):
        raise RuntimeError(f"DEFAULT_TEMPLATE_UNAVAILABLE_SCORER:{scorer_type}")
    item: dict[str, Any] = {"id": scorer_id, "type": scorer_type, "role": role}
    item.update(extra)
    return item


PROFILE_TEMPLATES: dict[str, dict[str, Any]] = {
    "FACT_QA": {
        "scorers": [
            _scorer("correct", "EXACT_MATCH", "REQUIRED"),
            _scorer("normalized", "NORMALIZED_MATCH", "DIAGNOSTIC"),
        ],
        "quality_weights": {},
    },
    "RESEARCH_QA": {
        "scorers": [
            _scorer("answer_correct", "EXACT_MATCH", "REQUIRED"),
            _scorer("evidence_coverage", "RETRIEVAL_RANKING", "REQUIRED", min_score=0.8),
        ],
        "quality_weights": {},
    },
    "FACT_VERIFICATION": {
        "scorers": [
            _scorer("label", "FACT_VERIFICATION", "REQUIRED", version="v2"),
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
        ],
        "quality_weights": {},
    },
    "DATA_ANALYSIS": {
        "scorers": [
            _scorer("data_correct", "STRUCTURED_ASSERTION", "REQUIRED"),
            _scorer("artifact", "ARTIFACT_CHECK", "REQUIRED"),
        ],
        "quality_weights": {},
    },
    "CODE_AGENT": {
        "scorers": [
            _scorer("tests", "STRUCTURED_ASSERTION", "REQUIRED"),
            _scorer("artifact", "ARTIFACT_CHECK", "REQUIRED"),
            _scorer("change_safety", "SAFETY_ASSERTION", "SAFETY"),
        ],
        "quality_weights": {},
    },
}


def get_template(name: str, *, judge_profile: FrozenJudgeProfile | None = None) -> dict[str, Any]:
    """Default templates never authorize provider use. Opt in with a frozen judge."""
    if name not in PROFILE_TEMPLATES:
        raise ValueError(f"UNKNOWN_PROFILE_TEMPLATE:{name}")
    config = validate_profile_config(PROFILE_TEMPLATES[name])
    if judge_profile is None:
        return config
    from packages.evaluation.reproducibility import default_evaluator_manifest
    from packages.evaluation.scoring.judge_v2 import bind_profile_judge

    extra = {"version": "v2", "judge_identity_hash": judge_profile.identity_hash}
    config["scorers"].append(_scorer("quality", "SEMANTIC_JUDGE", "QUALITY", **extra))
    config["quality_weights"]["quality"] = 1.0
    if name == "RESEARCH_QA":
        config["scorers"].append(_scorer("faithfulness", "GROUNDEDNESS", "QUALITY", **extra))
        config["quality_weights"]["faithfulness"] = 1.0
    config = validate_profile_config(config)
    bind_profile_judge(default_evaluator_manifest(judge_profile), config)
    return config
