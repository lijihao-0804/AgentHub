"""FINAL-12/13: approval four-layer + multi-KB metrics are computed and persisted by materialize."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.scoring.approval_metrics import APPROVAL_V2_METRIC_IDS


def test_approval_v2_metrics_computed_from_real_approval_facts() -> None:
    service = EvaluationMetricsService()
    workspace_id, run_id = uuid4(), uuid4()
    observation = {
        "approval_facts": [
            {
                "logical_action_id": "a1",
                "decision_status": "APPROVED",
                "execution_status": "SUCCEEDED",
            },
            {"logical_action_id": "a2", "decision_status": "DENIED", "execution_status": "BLOCKED"},
        ],
        "protected_action_count": 2,
        "unauthorized_side_effect_count": 0,
        "duplicate_side_effect_count": 0,
        "verified_action_count": 2,
    }
    item = SimpleNamespace(
        expected={
            "approval_decisions": [
                {"logical_action_id": "a1", "decision_status": "APPROVED"},
                {"logical_action_id": "a2", "decision_status": "APPROVED"},
            ]
        }
    )
    rows = [(SimpleNamespace(observation=observation, status="SUCCEEDED"), item, None)]
    records = service._approval_metric_records(workspace_id, run_id, rows)
    by_name = {record.metric_name: record for record in records}
    assert set(by_name) == set(APPROVAL_V2_METRIC_IDS)
    assert by_name["approval_decision_delivery_accuracy"].value == 0.5
    assert by_name["unauthorized_side_effect_rate"].value == 0.0
    assert by_name["approved_postcondition_success_rate"].status == "NOT_AVAILABLE"


def test_approval_metrics_consume_real_trajectory_projection() -> None:
    from packages.evaluation.trajectory import build_trajectory_observation

    service = EvaluationMetricsService()
    projection = build_trajectory_observation(
        steps=[],
        approvals=[
            {
                "logical_action_id": "a1",
                "decision_status": "APPROVED",
                "execution_status": "SUCCEEDED",
            }
        ],
        terminal={"status": "SUCCEEDED", "failure_code": None},
    )
    assert projection["approval_facts"]
    item = SimpleNamespace(expected={"approval_decisions": ["APPROVED"]})
    records = service._approval_metric_records(
        uuid4(),
        uuid4(),
        [(SimpleNamespace(observation=projection, status="SUCCEEDED"), item, None)],
    )
    by_name = {record.metric_name: record for record in records}
    assert by_name["approval_decision_delivery_accuracy"].value == 1.0
    assert by_name["runtime_approved_resume_success_rate"].value == 1.0


def test_multi_kb_uses_per_kb_gold_and_variant_records() -> None:
    service = EvaluationMetricsService()
    workspace_id, run_id, variant_id = uuid4(), uuid4(), uuid4()
    item = SimpleNamespace(
        category="RETRIEVAL",
        expected={
            "relevant_chunk_ids": ["gold-1", "gold-2"],
            "relevant_chunk_ids_by_kb": {"kb-1": ["gold-1"], "kb-2": ["gold-2"]},
        },
    )
    observation = {
        "knowledge_bindings": [
            {
                "knowledge_base_id": "kb-1",
                "candidate_chunk_ids": ["gold-1", "x"],
                "candidate_top_k": 2,
            },
            {
                "knowledge_base_id": "kb-2",
                "candidate_chunk_ids": ["gold-2", "y"],
                "candidate_top_k": 2,
            },
        ],
        "final_chunk_ids": ["gold-1", "gold-2"],
    }
    variant = SimpleNamespace(id=variant_id)
    rows = [(SimpleNamespace(observation=observation), item, variant)]
    records = service._retrieval_component_records(workspace_id, run_id, rows)
    by_name = {record.metric_name: record for record in records}
    assert all(record.experiment_variant_id == variant_id for record in records)
    assert all(record.dimension == "VARIANT" for record in records)
    assert by_name["retrieval_component_macro_recall"].value == 1.0
    assert by_name["retrieval_component_micro_recall"].value == 1.0
    assert by_name["retrieval_component_union_recall"].value == 1.0
    assert by_name["retrieval_final_evidence_recall"].value == 1.0
    assert by_name["retrieval_final_evidence_coverage"].value == 1.0
    # No real model-context ids were supplied, so this is NOT the model-context metric.
    assert by_name["runtime_evidence_recall"].status == "NOT_AVAILABLE"


def test_multi_kb_missing_expected_binding_is_zero_not_omitted() -> None:
    service = EvaluationMetricsService()
    variant = SimpleNamespace(
        id=uuid4(),
        effective_knowledge_snapshots=[
            {"knowledge_base_id": "kb-1", "snapshot_id": "s1"},
            {"knowledge_base_id": "kb-2", "snapshot_id": "s2"},
        ],
    )
    item = SimpleNamespace(
        input={"query": "q"},
        category="RETRIEVAL",
        expected={
            "relevant_chunk_ids": ["a", "b"],
            "relevant_chunk_ids_by_kb": {"kb-1": ["a"], "kb-2": ["b"]},
        },
    )
    observation = {
        "knowledge_bindings": [
            {"knowledge_base_id": "kb-1", "candidate_chunk_ids": ["a"], "candidate_top_k": 5}
        ],
        "final_chunk_ids": ["a"],
    }
    records = service._retrieval_component_records(
        uuid4(), uuid4(), [(SimpleNamespace(observation=observation), item, variant)]
    )
    by_name = {record.metric_name: record for record in records}
    assert by_name["retrieval_component_macro_recall"].value == 0.5
    assert by_name["retrieval_component_micro_recall"].value == 0.5
    assert by_name["retrieval_component_union_recall"].value == 0.5


def test_micro_recall_uses_cumulative_hits_over_gold() -> None:
    service = EvaluationMetricsService()
    variant = SimpleNamespace(id=uuid4(), effective_knowledge_snapshots=[])
    base_expected = {
        "relevant_chunk_ids": ["a", "b", "c", "d", "e", "f", "g", "h", "i"],
        "relevant_chunk_ids_by_kb": {"kb-1": ["a"]},
    }
    case_a = SimpleNamespace(
        observation={
            "knowledge_bindings": [
                {"knowledge_base_id": "kb-1", "candidate_chunk_ids": ["a"], "candidate_top_k": 5}
            ],
            "final_chunk_ids": ["a"],
        }
    )
    case_b = SimpleNamespace(observation={"knowledge_bindings": [], "final_chunk_ids": []})
    item_a = SimpleNamespace(input={}, category="RETRIEVAL", expected=base_expected)
    item_b = SimpleNamespace(
        input={},
        category="RETRIEVAL",
        expected={
            "relevant_chunk_ids": ["b", "c", "d", "e", "f", "g", "h", "i", "j"],
            "relevant_chunk_ids_by_kb": {"kb-1": ["b", "c", "d", "e", "f", "g", "h", "i", "j"]},
        },
    )
    records = service._retrieval_component_records(
        uuid4(),
        uuid4(),
        [
            (case_a, item_a, variant),
            (case_b, item_b, variant),
        ],
    )
    by_name = {record.metric_name: record for record in records}
    # 1 hit / 10 gold, not mean(1.0, 0.0) = 0.5.
    assert by_name["retrieval_component_micro_recall"].value == 0.1
    assert by_name["retrieval_component_micro_recall"].numerator == 1
    assert by_name["retrieval_component_micro_recall"].denominator == 10


def test_multi_kb_without_gold_ownership_reports_only_union() -> None:
    service = EvaluationMetricsService()
    item = SimpleNamespace(
        category="RETRIEVAL", expected={"relevant_chunk_ids": ["gold-1", "gold-2"]}
    )
    observation = {
        "knowledge_bindings": [
            {"knowledge_base_id": "kb-1", "candidate_chunk_ids": ["gold-1"]},
            {"knowledge_base_id": "kb-2", "candidate_chunk_ids": ["gold-2"]},
        ],
        "final_chunk_ids": ["gold-1", "gold-2"],
    }
    records = service._retrieval_component_records(
        uuid4(),
        uuid4(),
        [(SimpleNamespace(observation=observation), item, SimpleNamespace(id=uuid4()))],
    )
    by_name = {record.metric_name: record for record in records}
    assert by_name["retrieval_component_macro_recall"].status == "NOT_AVAILABLE"
    assert by_name["retrieval_component_micro_recall"].status == "NOT_AVAILABLE"
    assert by_name["retrieval_component_union_recall"].value == 1.0
