"""Local mutations of catalog contracts and synthetic metering probes."""

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import pytest

from packages.evaluation.metrics_service import EvaluationMetricsService
from scripts import evaluation_catalog_audit as audit


def test_catalog_minimums_and_channel_contracts():
    assert audit.catalog_issues(audit.RECIPES, audit.external.REQUIRED) == []


def test_missing_evidence_duplicate_recipe_and_dropped_check():
    recipes = [
        replace(r, evidence=("decision",)) if r.key == "APPROVAL" else r for r in audit.RECIPES
    ]
    checks = deepcopy(audit.external.REQUIRED)
    checks["INTERACTIVE_UI"].remove("rendered")
    checks["VOICE"].add("undefined")
    assert set(audit.catalog_issues([*recipes, recipes[0]], checks)) == {
        "duplicate_recipe",
        "evidence/APPROVAL/execution",
        "check/INTERACTIVE_UI/rendered",
        "unknown_check/VOICE",
    }


@pytest.mark.parametrize(
    ("change", "issue"),
    [
        ({"role": "DIAGNOSTIC"}, "hard_scorer/RESEARCH_TEAM/MULTI_AGENT_ORCHESTRATION@v2"),
        ({"version": "v1"}, "hard_scorer/RESEARCH_TEAM/MULTI_AGENT_ORCHESTRATION@v2"),
        ({"implementation": "other"}, "implementation/RESEARCH_TEAM/MULTI_AGENT_ORCHESTRATION@v2"),
    ],
)
def test_downgrading_a_mandatory_worker_check(change, issue):
    team = next(r for r in audit.RECIPES if r.key == "RESEARCH_TEAM")
    config = team.config()
    next(s for s in config["scorers"] if s["type"] == "MULTI_AGENT_ORCHESTRATION").update(change)
    changed = SimpleNamespace(
        key=team.key, category=team.category, evidence=team.evidence, config=lambda: config
    )
    recipes = [changed if r is team else r for r in audit.RECIPES]
    assert issue in audit.catalog_issues(recipes, audit.external.REQUIRED)


def test_meter_detects_only_changed_denominators_and_missing_as_zero():
    metrics = audit._usage(0)
    altered = deepcopy(metrics)
    assert audit.meter_issues(metrics, altered) == []
    altered["total_tokens"]["sample_count"] = 0
    altered["unknown_usage_count"]["value"] = 0
    assert audit.meter_issues(metrics, altered) == [
        "usage_denominator/total_tokens",
        "usage_value/unknown_usage_count",
    ]


def test_usage_counts_distinct_items_per_variant_independently_of_latency():
    item = SimpleNamespace(id=UUID(int=1), category="KNOWLEDGE_QA", expected={"answer": "ok"})
    rows = []
    for arm in (1, 2):
        variant = SimpleNamespace(id=UUID(int=arm))
        for repeat in (0, 1):
            case = SimpleNamespace(
                id=UUID(int=2 * arm + repeat),
                repetition_index=repeat,
                status="SUCCEEDED",
                observation={"answer": "ok"},
                latency_ms=0 if arm == 2 and repeat == 0 else None,
                input_tokens=8 if arm == 1 else None,
                output_tokens=2 if arm == 1 else None,
                total_tokens=10 if arm == 1 else None,
                cached_tokens=0 if arm == 1 else None,
                cost_amount=None,
                cost_currency=None,
            )
            rows.append((case, item, variant))
    result = EvaluationMetricsService()._metrics_output(UUID(int=10), rows)
    first, second = (result["variants"][str(UUID(int=i))] for i in (1, 2))
    overall = result["overall"]
    assert first["latency_p95_ms"]["status"] == "NOT_AVAILABLE"
    assert overall["latency_p95_ms"]["sample_count"] == 1
    assert overall["latency_p95_ms"]["evaluator_version"] == "latency-v2"
    assert second["total_tokens"]["status"] == "NOT_AVAILABLE"
    assert second["total_tokens"]["sample_count"] == 0
    assert second["known_total_tokens_count"]["value"] == 0
    assert second["unknown_usage_count"]["value"] == 2
    for scope, count in ((first, 1), (overall, 2), (overall["categories"][item.category], 2)):
        for field, total in (("input", 16), ("output", 4), ("total", 20), ("cached", 0)):
            amount = scope[f"{field}_tokens"]
            known = scope[f"known_{field}_tokens_count"]
            assert amount["value"] == total and known["value"] == 2
            for metric in (amount, known):
                assert metric["evaluator_version"] == "v1"
                assert metric["sample_count"] == count
                assert metric["details"] == {"execution_count": 2, "dataset_item_count": count}
        unknown = scope["unknown_usage_count"]
        assert unknown["sample_count"] == count
        assert unknown["details"] == {"execution_count": 2 * count, "dataset_item_count": count}


def test_audit_preserves_unknown_cost_and_missing_slot(monkeypatch):
    assert audit.audit()["issues"] == []
    original = audit.external.summarize
    monkeypatch.setattr(
        audit.external, "summarize", lambda rows: {**original(rows), "cost_cny": "0", "missing": 0}
    )
    assert audit.audit()["issues"] == ["external_missing_cost", "external_missing_trial"]
