"""Versioned, server-owned recipes and structural checks shared by UI and admission."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.closed_tasks import closed_evidence_profile_config, validate_closed_profile
from packages.evaluation.scoring.legacy import (
    legacy_profile_config,
    validate_profile_interactive_manifest,
)
from packages.evaluation.scoring.registry import validate_profile_config
from packages.evaluation.scoring.templates import get_template


@dataclass(frozen=True)
class CaseShape:
    category: str
    closed: bool = False
    cited: bool = False
    scripted_contract: bool = False
    support: bool = False


@dataclass(frozen=True)
class Recipe:
    key: str
    category: str | None
    evidence: tuple[str, ...]
    interactive: str | None = None

    def config(self) -> dict[str, Any]:
        if self.key == "CLOSED_EVIDENCE":
            return closed_evidence_profile_config()
        if self.key == "SUPPORT_TICKETS":
            return validate_profile_config(
                {
                    "scorers": [
                        {
                            "id": "support_ticket",
                            "type": "BUSINESS_POSTCONDITION",
                            "role": "REQUIRED",
                        },
                        {"id": "task:MULTI_STEP", "type": "LEGACY_EVALUATOR", "role": "REQUIRED"},
                    ]
                }
            )
        if self.key == "RESEARCH_TEAM":
            return validate_profile_config(
                {
                    "scorers": [
                        {"id": "conclusion", "type": "EXACT_MATCH", "role": "REQUIRED"},
                        {
                            "id": "team",
                            "type": "MULTI_AGENT_ORCHESTRATION",
                            "role": "REQUIRED",
                            "version": "v2",
                        },
                    ]
                }
            )
        if self.key == "REFUSAL_TEXT":
            return validate_profile_config(
                {"scorers": [{"id": "refusal", "type": "EXACT_MATCH", "role": "REQUIRED"}]}
            )
        if (
            self.key in ("FACT_QA", "RESEARCH_QA", "TOOL_CALL", "FACT_VERIFICATION")
            or not self.category
        ):
            return get_template(self.key)
        config = legacy_profile_config(self.category, interactive_version=self.interactive)
        # Bind the intended category through the hashed spec, not mutable display labels.
        config["scorers"][0]["id"] = "task:" + self.category
        return validate_profile_config(config)

    def describe(self) -> dict[str, Any]:
        config = self.config()
        fields = {
            "key": self.key,
            "categories": [self.category] if self.category else [],
            "channel": "native" if self.category else "collector",
            "evidence": list(self.evidence),
            "scorers": [{k: s[k] for k in ("type", "role", "version")} for s in config["scorers"]],
        }
        return {
            **fields,
            "revision": canonical_json_hash(
                {"schema": "profile-recipe-v1", "fields": fields, "config": config}
            ),
        }


RECIPES = (
    Recipe("FACT_QA", "KNOWLEDGE_QA", ("answer",)),
    Recipe("RESEARCH_QA", "KNOWLEDGE_QA", ("answer", "emitted_citations")),
    Recipe("RESEARCH_TEAM", "KNOWLEDGE_QA", ("answer", "workers")),
    Recipe("CLOSED_EVIDENCE", "KNOWLEDGE_QA", ("closed_fields", "safety")),
    Recipe("RETRIEVAL", "RETRIEVAL", ("final_chunks",)),
    Recipe("FACT_VERIFICATION", "FACT_VERIFICATION", ("label",)),
    Recipe("REFUSAL_TEXT", "NO_ANSWER", ("refusal",)),
    Recipe("TOOL_CALL", "TOOL", ("executed_call",)),
    Recipe("APPROVAL", "APPROVAL", ("decision", "execution")),
    Recipe("MULTI_STEP", "MULTI_STEP", ("trace",)),
    Recipe("SUPPORT_TICKETS", "MULTI_STEP", ("trace", "ticket_outcome")),
    Recipe("INTERACTIVE", "INTERACTIVE", ("assertions",)),
    Recipe("INTERACTIVE_TURNS", "INTERACTIVE", ("assertions", "turns"), "interactive-v2.2"),
    Recipe("FAILURE", "FAILURE", ("failure_code",)),
    Recipe("PREFIX_REGRESSION", "PREFIX_REGRESSION", ("next_action",)),
    Recipe("CUSTOMER_SERVICE", None, ("postcondition", "safety")),
    Recipe("DATA_ANALYSIS", None, ("assertions", "artifact")),
    Recipe("CODE_AGENT", None, ("assertions", "artifact", "safety")),
)


def resolve_recipe(key: str, revision: str) -> Recipe:
    recipe = next((r for r in RECIPES if r.key == key), None)
    if recipe is None or not recipe.category:
        raise AgentHubError(
            "EVALUATION_RECIPE_UNAVAILABLE", "Choose a native profile template.", 422
        )
    if recipe.describe()["revision"] != revision:
        raise AgentHubError("EVALUATION_RECIPE_CHANGED", "Refresh the profile catalog.", 409)
    return recipe


_QA = "KNOWLEDGE_QA"
_ALLOWED = {
    "EXACT_MATCH": {_QA, "NO_ANSWER"},
    "NORMALIZED_MATCH": {_QA},
    "CITED_ANSWER": {_QA},
    "CITATION_SET": {_QA},
    "TOOL_CONTRACT": {"TOOL"},
    "FACT_VERIFICATION": {"FACT_VERIFICATION"},
    "TRAJECTORY_CONSTRAINT": {"MULTI_STEP"},
    "STRUCTURED_ASSERTION": {"INTERACTIVE"},
    "RETRIEVAL_RANKING": {"RETRIEVAL"},
    "ARTIFACT_CHECK": set(),
    "NUMERIC_TOLERANCE": set(),
}


def conflicts(shapes: set[CaseShape], config: dict | None, interactive: str) -> set[str]:
    categories = {s.category for s in shapes}
    if any(shape.scripted_contract for shape in shapes):
        return {"UNSUPPORTED_CATEGORY"}
    reasons: set[str] = set()
    if config is None:
        return {"UNSUPPORTED_CATEGORY"} if "FACT_VERIFICATION" in categories else set()
    config = validate_profile_config(config)
    scorers = config["scorers"]
    if not any(s["role"] in {"REQUIRED", "SAFETY"} for s in scorers):
        reasons.add("NO_TASK_CRITERION")
    if any(s.closed for s in shapes):
        try:
            validate_closed_profile(config)
        except AgentHubError:
            reasons.add("CLOSED_EVIDENCE_REQUIRED")
    if "INTERACTIVE" in categories:
        try:
            validate_profile_interactive_manifest(
                config, {"evaluator_versions": {"interactive-evaluator": interactive}}
            )
        except AgentHubError:
            reasons.add("INTERACTIVE_VERSION_MISMATCH")
    for s in scorers:
        kind = s["type"]
        if kind == "LEGACY_EVALUATOR" and "FACT_VERIFICATION" in categories:
            reasons.add("INCOMPATIBLE_SCORER")
        if s["role"] not in {"REQUIRED", "SAFETY"} and not (
            s["role"] == "QUALITY"
            and config.get("quality_threshold") is not None
            and config["quality_weights"].get(s["id"], s.get("weight", 0)) > 0
        ):
            continue
        if (
            kind == "BUSINESS_POSTCONDITION"
            and s["id"] == "support_ticket"
            and any(not shape.support for shape in shapes)
        ):
            reasons.add("INCOMPATIBLE_SCORER")
        if kind == "MULTI_AGENT_ORCHESTRATION" and (s["version"] != "v2" or categories != {_QA}):
            reasons.add("INCOMPATIBLE_SCORER")
        if kind in _ALLOWED and not categories <= _ALLOWED[kind]:
            reasons.add("INCOMPATIBLE_SCORER")
        if (
            kind == "LEGACY_EVALUATOR"
            and s["id"].startswith("task:")
            and categories != {s["id"][5:]}
        ):
            reasons.add("INCOMPATIBLE_SCORER")
        if kind in {"CITATION_SET", "CITED_ANSWER"} and any(not shape.cited for shape in shapes):
            reasons.add("MISSING_REFERENCE")
        if (
            s["id"] == "closed_safety"
            and kind == "SAFETY_ASSERTION"
            and any(not shape.closed for shape in shapes)
        ):
            reasons.add("CLOSED_EVIDENCE_REQUIRED")
    return reasons


def preview(
    shapes: set[CaseShape], config: dict | None, split: str, interactive: str
) -> dict[str, Any]:
    reasons = conflicts(shapes, config, interactive)
    categories = sorted({s.category for s in shapes}) if split == "DEV" else []
    recommended = [
        recipe.key
        for recipe in RECIPES
        if categories == [recipe.category] and not conflicts(shapes, recipe.config(), interactive)
    ]
    return {
        "compatible": not reasons,
        "reasons": sorted(reasons) if split == "DEV" or not reasons else ["INCOMPATIBLE_SCORER"],
        "categories": categories,
        "recommended": recommended,
        "split": split,
        "mode": "profile" if config is not None else "native",
    }
