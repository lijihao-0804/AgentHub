"""FINAL-12/13: approval four-layer + multi-KB metrics are computed and persisted by materialize."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.scoring.approval_metrics import APPROVAL_V2_METRIC_IDS


def test_approval_v2_metrics_computed_from_observations() -> None:
    service = EvaluationMetricsService()
    workspace_id, run_id = uuid4(), uuid4()
    observation = {
        "approvals": [
            {
                "logical_action_id": "a1",
                "decision_status": "APPROVED",
                "execution_status": "SUCCEEDED",
            },
            {"logical_action_id": "a2", "decision_status": "DENIED", "execution_status": "BLOCKED"},
        ],
        "business_outcome": {"success": True},
    }
    rows = [(SimpleNamespace(observation=observation, status="SUCCEEDED"), None, None)]
    records = service._approval_metric_records(workspace_id, run_id, rows)
    by_name = {record.metric_name: record for record in records}
    assert set(by_name) == set(APPROVAL_V2_METRIC_IDS)
    assert by_name["approved_postcondition_success_rate"].value == 1.0
    assert by_name["approved_postcondition_success_rate"].status == "AVAILABLE"
    assert by_name["runtime_denied_dispatch_rate"].value == 0.0


def test_multi_kb_component_and_runtime_evidence_metrics() -> None:
    service = EvaluationMetricsService()
    workspace_id, run_id = uuid4(), uuid4()
    item = SimpleNamespace(
        category="RETRIEVAL", expected={"relevant_chunk_ids": ["gold-1", "gold-2"]}
    )
    observation = {
        "knowledge_bindings": [
            {
                "knowledge_base_id": "kb-1",
                "candidate_chunk_ids": ["gold-1", "x"],
            },
            {
                "knowledge_base_id": "kb-2",
                "candidate_chunk_ids": ["gold-2", "y"],
            },
        ],
        "final_chunk_ids": ["gold-1", "gold-2"],
    }
    rows = [(SimpleNamespace(observation=observation), item, None)]
    records = service._retrieval_component_records(workspace_id, run_id, rows)
    by_name = {record.metric_name: record for record in records}
    assert by_name["retrieval_component_macro_recall"].value == 0.5
    assert by_name["retrieval_component_micro_recall"].value == 0.5
    assert by_name["runtime_evidence_recall"].value == 1.0
    assert by_name["runtime_evidence_coverage"].value == 1.0
