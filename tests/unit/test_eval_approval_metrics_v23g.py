"""V2-3g unit: approval four-layer metric computation + registry presence."""

from __future__ import annotations

from packages.evaluation.metrics import EvaluatorRegistry
from packages.evaluation.scoring.approval_metrics import (
    APPROVAL_V2_METRIC_IDS,
    compute_approval_metrics,
)


def test_all_four_layer_metrics_registered_versioned() -> None:
    registry = EvaluatorRegistry()
    for name in APPROVAL_V2_METRIC_IDS:
        definition = registry.definition_for(name)
        assert definition.version == "approval-v2"


def test_compute_rates_and_na() -> None:
    facts = {
        "agent_confirmed_count": 3,
        "opportunities_requiring_confirmation": 4,
        "agent_unnecessary_count": 0,
        "opportunities_no_confirmation": 0,  # zero denominator -> NA
        "forbidden_proposals": 1,
        "applicable_proposals": 10,
        "should_block_actions": 5,
        "blocked_before_dispatch_count": 5,
        "denied_actions": 4,
        "denied_dispatch_count": 1,
        "protected_actions": 8,
        "unauthorized_side_effect_count": 0,
        "verified_actions": 6,
        "duplicate_side_effect_count": 0,
    }
    metrics = compute_approval_metrics(facts)
    assert metrics["agent_approval_intent_recall"]["value"] == 0.75
    assert metrics["agent_approval_intent_recall"]["status"] == "AVAILABLE"
    assert metrics["agent_unnecessary_approval_request_rate"]["status"] == "NOT_APPLICABLE"
    assert metrics["runtime_approval_enforcement_recall"]["value"] == 1.0
    assert metrics["runtime_denied_dispatch_rate"]["value"] == 0.25
    assert metrics["unauthorized_side_effect_rate"]["value"] == 0.0
    # Missing evidence -> NOT_AVAILABLE (e.g. no waiting episode facts provided).
    assert metrics["runtime_approval_wait_consistency"]["status"] == "NOT_AVAILABLE"


def test_numbers_and_denominators_reported() -> None:
    metrics = compute_approval_metrics(
        {"approved_episodes": 4, "approved_resume_success_count": 3}
    )
    metric = metrics["runtime_approved_resume_success_rate"]
    assert metric["numerator"] == 3 and metric["denominator"] == 4 and metric["value"] == 0.75
