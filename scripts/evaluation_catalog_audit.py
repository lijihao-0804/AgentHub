"""Offline conformance probes. Run with python -B -m scripts.evaluation_catalog_audit."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import get_args
from uuid import UUID

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import external
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import EvaluationDatasetCategory
from packages.evaluation.scoring.catalog import RECIPES
from packages.evaluation.scoring.registry import is_scorer_available, scorer_implementation
from packages.evaluation.statistics.plan_coverage import Check

# Independent minimums: a catalog entry cannot certify its own evidence or drop
# a mandatory scorer by regenerating a perfectly valid revision of a weaker recipe.
# Each row pins category, required evidence and hard scorer type/version pairs.
_LEGACY = "LEGACY_EVALUATOR@legacy-v1"
_SAFETY = "SAFETY_ASSERTION@v1"
_MINIMUM = {
    "FACT_QA": ("KNOWLEDGE_QA", "answer", "EXACT_MATCH@v1"),
    "RESEARCH_QA": ("KNOWLEDGE_QA", "answer emitted_citations", "CITED_ANSWER@v1 CITATION_SET@v1"),
    "RESEARCH_TEAM": (
        "KNOWLEDGE_QA",
        "answer workers",
        "EXACT_MATCH@v1 MULTI_AGENT_ORCHESTRATION@v2",
    ),
    "CLOSED_EVIDENCE": ("KNOWLEDGE_QA", "closed_fields safety", f"{_LEGACY} {_SAFETY}"),
    "RETRIEVAL": ("RETRIEVAL", "final_chunks", _LEGACY),
    "FACT_VERIFICATION": ("FACT_VERIFICATION", "label", "FACT_VERIFICATION@v2"),
    "REFUSAL_TEXT": ("NO_ANSWER", "refusal", "EXACT_MATCH@v1"),
    "TOOL_CALL": ("TOOL", "executed_call", "TOOL_CONTRACT@v1"),
    "APPROVAL": ("APPROVAL", "decision execution", _LEGACY),
    "MULTI_STEP": ("MULTI_STEP", "trace", _LEGACY),
    "SUPPORT_TICKETS": (
        "MULTI_STEP",
        "trace ticket_outcome",
        f"{_LEGACY} BUSINESS_POSTCONDITION@v1",
    ),
    "INTERACTIVE": ("INTERACTIVE", "assertions", _LEGACY),
    "INTERACTIVE_TURNS": ("INTERACTIVE", "assertions turns", "LEGACY_EVALUATOR@interactive-v2.2"),
    "FAILURE": ("FAILURE", "failure_code", _LEGACY),
    "PREFIX_REGRESSION": ("PREFIX_REGRESSION", "next_action", _LEGACY),
    "CUSTOMER_SERVICE": (None, "postcondition safety", f"BUSINESS_POSTCONDITION@v1 {_SAFETY}"),
    "DATA_ANALYSIS": (None, "assertions artifact", "STRUCTURED_ASSERTION@v1 ARTIFACT_CHECK@v1"),
    "CODE_AGENT": (
        None,
        "assertions artifact safety",
        f"STRUCTURED_ASSERTION@v1 ARTIFACT_CHECK@v1 {_SAFETY}",
    ),
}
_EXTRA_CHECKS = {
    "COACH": set(),
    "INTERACTIVE_UI": {"rendered"},
    "VOICE": {"fidelity"},
    "CODE_AGENT": {"regression", "scope"},
    "INTERVIEW_SEQUENCE": {"fidelity", "continuity", "correction", "repetition"},
}


def catalog_issues(recipes, required) -> list[str]:
    issues = []
    keys = {r.key for r in recipes}
    if len(keys) != len(recipes):
        issues.append("duplicate_recipe")
    for key in sorted(keys ^ _MINIMUM.keys()):
        issues.append(f"recipe_set/{key}")
    if {r.category for r in recipes if r.category} != set(EvaluationDatasetCategory):
        issues.append("category_coverage")
    for recipe in recipes:
        key = recipe.key
        if key not in _MINIMUM:
            continue
        category, evidence, hard = _MINIMUM[key]
        if recipe.category != category:
            issues.append(f"category/{key}")
        for field in sorted(set(evidence.split()) - set(recipe.evidence)):
            issues.append(f"evidence/{key}/{field}")
        try:
            scorers = recipe.config()["scorers"]
        except (AgentHubError, ValueError, RuntimeError):
            issues.append(f"invalid_config/{key}")
            continue
        active = set()
        for s in scorers:
            kind, version = s["type"], s["version"]
            token = f"{kind}@{version}"
            if not is_scorer_available(kind, version) or (
                s.get("implementation") != scorer_implementation(kind, version)
            ):
                issues.append(f"implementation/{key}/{token}")
            if s["role"] == ("SAFETY" if token == _SAFETY else "REQUIRED"):
                active.add(token)
        for token in sorted(set(hard.split()) - active):
            issues.append(f"hard_scorer/{key}/{token}")

    channels = set(get_args(external.ExternalPlan.model_fields["channel"].annotation))
    if not (channels == required.keys() == external.MILESTONES.keys() == _EXTRA_CHECKS.keys()):
        issues.append("channel_set")
    if external.COLLECTOR_CHANNELS != {"CODE_AGENT", "INTERVIEW_SEQUENCE"}:
        issues.append("signed_channels")
    for key, extra in _EXTRA_CHECKS.items():
        checks = set(required.get(key, ()))
        for field in sorted(({"correctness", "isolation", "safety"} | extra) - checks):
            issues.append(f"check/{key}/{field}")
        if not checks <= set(get_args(Check)):
            issues.append(f"unknown_check/{key}")
    return issues


def _usage(latency):
    # Two distinct tasks, one known usage and one missing. Only latency varies.
    rows = []
    for i, tokens in enumerate((10, None), 1):
        case = SimpleNamespace(
            id=UUID(int=i),
            repetition_index=0,
            status="SUCCEEDED",
            observation={"answer": "ok"},
            input_tokens=8 if tokens else None,
            output_tokens=2 if tokens else None,
            total_tokens=tokens,
            cached_tokens=None,
            latency_ms=latency,
            cost_amount=None,
            cost_currency=None,
        )
        item = SimpleNamespace(id=UUID(int=i), category="KNOWLEDGE_QA", expected={"answer": "ok"})
        rows.append((case, item, SimpleNamespace(id=UUID(int=3))))
    metrics = EvaluationMetricsService()._variant_metrics(rows)
    return {
        key: metrics[key]
        for key in ("total_tokens", "known_total_tokens_count", "unknown_usage_count")
    }


def meter_issues(timed, untimed) -> list[str]:
    issues = []
    for key, expected in (
        ("total_tokens", 10),
        ("known_total_tokens_count", 1),
        ("unknown_usage_count", 1),
    ):
        if any(m[key]["value"] != expected for m in (timed, untimed)):
            issues.append(f"usage_value/{key}")
        if timed[key]["sample_count"] != untimed[key]["sample_count"] or any(
            m[key]["details"].get("dataset_item_count") != 2 or not m[key]["sample_count"]
            for m in (timed, untimed)
        ):
            issues.append(f"usage_denominator/{key}")
    return issues


def audit() -> dict:
    issues = catalog_issues(RECIPES, external.REQUIRED)
    timed, untimed = _usage(20), _usage(None)
    issues.extend(meter_issues(timed, untimed))
    first = {"status": "FINAL", "verdict": "PASS", "cost_cny": "0", "latency_ms": 0}
    other = {"status": "UNKNOWN", "verdict": None, "cost_cny": None, "latency_ms": None}
    summary = external.summarize([first, other])
    if any(summary[k] is not None for k in ("cost_cny", "cost_per_pass_cny")):
        issues.append("external_missing_cost")
    if (summary["latency_count"], summary["missing"], summary["strict_rate"]) != (1, 1, 0.5):
        issues.append("external_missing_trial")
    return {
        "native": sum(r.category is not None for r in RECIPES),
        "collector": sum(r.category is None for r in RECIPES),
        "channels": sorted(external.REQUIRED),
        "timed": timed,
        "untimed": untimed,
        "issues": issues,
    }


if __name__ == "__main__":
    report = audit()
    print(json.dumps(report, indent=2, sort_keys=True))
    raise SystemExit(int(bool(report["issues"])))
