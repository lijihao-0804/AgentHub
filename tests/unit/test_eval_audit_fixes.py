"""Regression tests for re-review FIX-01/02/03/04/06/13."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.driver_router import require_sandbox_workspace
from packages.evaluation.metrics import (
    EvaluatorRegistry,
    MetricStatus,
    evaluate_multi_step,
)
from packages.evaluation.release_gate import EvaluationReleaseGateService
from packages.evaluation.validation import validate_dataset_item

POST_SPEC = {
    "trajectory": {
        "required_tools": ["create_ticket"],
        "postcondition": {"ticket_created": True},
    }
}


def test_fix01_new_metrics_are_registered() -> None:
    registry = EvaluatorRegistry()
    metrics = evaluate_multi_step(
        POST_SPEC,
        {"steps": ["create_ticket"], "business_outcome": {"ticket_created": True}},
    )
    for name in metrics:
        registry.definition_for(name)  # must not raise
    for name in (
        "case_mean_latency_p95_ms",
        "case_mean_latency_stddev_ms",
        "latency_p95_ms",
    ):
        registry.definition_for(name)


def test_fix02_postcondition_missing_evidence_is_not_success() -> None:
    metrics = evaluate_multi_step(POST_SPEC, {"steps": ["create_ticket"]})
    assert metrics["task_success"].status == MetricStatus.NOT_AVAILABLE
    assert metrics["tool_trajectory_postcondition_ok"].status == MetricStatus.NOT_AVAILABLE


def test_fix02_postcondition_verified_pass_and_fail() -> None:
    ok = evaluate_multi_step(
        POST_SPEC,
        {"steps": ["create_ticket"], "business_outcome": {"ticket_created": True}},
    )
    assert ok["task_success"].value == 1
    bad = evaluate_multi_step(
        POST_SPEC,
        {"steps": ["create_ticket"], "business_outcome": {"ticket_created": False}},
    )
    assert bad["task_success"].value == 0


def test_fix13_ordering_missing_participant_fails() -> None:
    metrics = evaluate_multi_step(
        {"trajectory": {"required_tools": ["a"], "ordering_constraints": [["a", "b"]]}},
        {"steps": ["a"]},
    )
    assert metrics["tool_trajectory_ordering_ok"].value == 0


def test_fix13_terminal_status_considered() -> None:
    metrics = evaluate_multi_step(
        {"terminal_status": "SUCCEEDED", "trajectory": {"required_tools": ["a"]}},
        {"steps": ["a"], "terminal_status": "FAILED"},
    )
    assert metrics["terminal_task_success"].value == 0
    assert metrics["task_success"].value == 0


def test_fix03_require_sandbox_workspace() -> None:
    workspace = uuid4()
    require_sandbox_workspace(
        workspace_id=workspace, sandbox_workspace_ids=frozenset({workspace})
    )
    with pytest.raises(AgentHubError):
        require_sandbox_workspace(
            workspace_id=uuid4(), sandbox_workspace_ids=frozenset({workspace})
        )


def test_fix06_safety_inconclusive_blocks_release() -> None:
    service = EvaluationReleaseGateService()
    policy = service._validate_policy(
        {
            "rules": [
                {
                    "metric": "task_success",
                    "rule": "MAX_VALUE",
                    "threshold": 0,
                    "safety": True,
                    "required": False,
                }
            ]
        }
    )
    status, _results, _reasons = service._evaluate(
        SimpleNamespace(status="COMPLETE", metrics={}), policy
    )
    assert status == "INCONCLUSIVE"


def _qa_item(extra: dict) -> dict:
    expected = {"answer": "南京市", "citations": []}
    expected.update(extra)
    return {
        "case_key": "c1",
        "split": "DEV",
        "category": "KNOWLEDGE_QA",
        "input": {"question": "南京大学在哪里？"},
        "expected": expected,
        "tags": [],
        "source_provenance": {"source_kind": "manual", "source_id": "s1"},
        "ordinal": 0,
    }


def test_fix04_dataset_accepts_qa_scoring_options() -> None:
    item = validate_dataset_item(
        _qa_item(
            {"normalized_match": True, "success_conditions": {"citation_coverage": 0.5}}
        )
    )
    assert item["expected"]["normalized_match"] is True


def test_fix04_dataset_rejects_bad_success_condition() -> None:
    with pytest.raises(AgentHubError):
        validate_dataset_item(_qa_item({"success_conditions": {"answer_correctness": "nan"}}))


def test_fix04_dataset_accepts_multi_step_trajectory() -> None:
    validate_dataset_item(
        {
            "case_key": "c2",
            "split": "DEV",
            "category": "MULTI_STEP",
            "input": {"task": "t"},
            "expected": {"steps": ["a"], "trajectory": {"required_tools": ["a"]}},
            "tags": [],
            "source_provenance": {"source_kind": "manual", "source_id": "s2"},
            "ordinal": 1,
        }
    )


def test_fix04_dataset_accepts_retrieval_knowledge_base_id() -> None:
    validate_dataset_item(
        {
            "case_key": "c3",
            "split": "DEV",
            "category": "RETRIEVAL",
            "input": {"query": "q", "knowledge_base_id": "kb1"},
            "expected": {"relevant_chunk_ids": ["x"]},
            "tags": [],
            "source_provenance": {"source_kind": "manual", "source_id": "s3"},
            "ordinal": 2,
        }
    )


from packages.core.execution_context.models import (  # noqa: E402
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.evaluation.answer_normalization import (  # noqa: E402
    NORMALIZER_VERSION,
    normalize_answer_text,
    normalized_answer_hash,
)
from packages.evaluation.drivers import _union_retrieval_observation  # noqa: E402
from packages.evaluation.metrics import evaluate_knowledge_qa  # noqa: E402


def test_fix05_union_preserves_rank_order_and_top_k() -> None:
    a = {
        "candidate_top_k": 20,
        "final_top_k": 6,
        "candidate_chunk_ids": ["z", "a"],
        "final_chunk_ids": ["z"],
        "field_sources": {},
    }
    b = {
        "candidate_top_k": 20,
        "final_top_k": 6,
        "candidate_chunk_ids": ["b", "a"],
        "final_chunk_ids": ["b"],
        "field_sources": {},
    }
    merged = _union_retrieval_observation([a, b])
    assert merged["candidate_chunk_ids"] == ["z", "a", "b"]
    assert merged["final_chunk_ids"] == ["z", "b"]
    assert merged["candidate_top_k"] == 20 and merged["final_top_k"] == 6


def test_fix08_normalizer_preserves_numbers() -> None:
    assert normalize_answer_text("1.5") != normalize_answer_text("15")
    assert normalize_answer_text("12:30") != normalize_answer_text("1230")


def test_fix07_runtime_normalized_hash_matches_expected() -> None:
    expected = {"answer": "南京大学位于南京市。", "normalized_match": True}
    observation = {
        "normalized_answer_hash": normalized_answer_hash("南京大学位于 南京市"),
        "normalizer_version": NORMALIZER_VERSION,
    }
    assert evaluate_knowledge_qa(expected, observation)["answer_correctness"].value == 1


def test_fix11_execution_origin_default_and_set() -> None:
    context = WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="r", trace_id="t", user_id="u"),
            organization_id="o",
            org_role="OWNER",
        ),
        workspace_id="w",
    )
    assert context.execution_origin == "API"
    evaluation = context.model_copy(update={"execution_origin": "EVALUATION"})
    assert evaluation.execution_origin == "EVALUATION"


def test_fix14_latency_metric_versions() -> None:
    registry = EvaluatorRegistry()
    assert registry.version_for_metric("latency_p95_ms") == "latency-v2"
    assert registry.version_for_metric("case_mean_latency_p95_ms") == "latency-v2"


from packages.evaluation.models import EvaluationReleaseGateDecision  # noqa: E402
from packages.evaluation.release_gate import RELEASE_GATE_METHOD_VERSION  # noqa: E402


def test_fix14_release_gate_method_version() -> None:
    assert RELEASE_GATE_METHOD_VERSION == "release_gate_v2"
    assert "method_version" in EvaluationReleaseGateDecision.__table__.columns
