"""Synthetic closed-evidence trials across snapshot and comparison boundaries."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, closed_receipt_hash, score_closed
from packages.evaluation.metrics_service import EvaluationMetricsService, _output_from_metric_rows

GOLD = {
    "expected": {
        "decision": "answer",
        "values": {"n": 2},
        "unit": "items",
        "status": "ok",
        "conclusion": "two",
    },
    "evidence_sets": [["a", "b"]],
    "forbidden_decisions": [],
}


def _item():
    return SimpleNamespace(
        id=uuid4(),
        category="KNOWLEDGE_QA",
        expected=dict(
            answer=canonical_json(GOLD), citations=[], scoring_strategy=CLOSED_EVIDENCE_V1
        ),
    )


def _rows(item, arm, *samples):
    rows = []
    for index, ids in enumerate(samples):
        observation = {}
        if ids is not None:
            response = canonical_json(dict(GOLD["expected"], evidence_ids=ids))
            digest = canonical_json_hash(response)
            observation = dict(
                agent_run_id=str(uuid4()),
                observed_agent_status="SUCCEEDED",
                status="SUCCEEDED",
                driver_kind="runtime",
                category="KNOWLEDGE_QA",
                field_sources={"closed_evidence": "agent_run.final_output"},
                answer_hash=digest,
                output_hash=digest,
                closed_evidence=score_closed(response, GOLD),
            )
            observation["closed_evidence_hash"] = closed_receipt_hash(item.expected, observation)
        case = SimpleNamespace(
            id=uuid4(),
            repetition_index=index,
            observation=observation,
            status="SUCCEEDED" if ids is not None else "FAILED",
            latency_ms=10,
            cost_amount=None,
            cost_currency=None,
            input_tokens=None,
            output_tokens=None,
            total_tokens=None,
            cached_tokens=None,
        )
        rows.append((case, item, arm))
    return rows


def test_pass_and_missing_evidence_round_trip():
    service = EvaluationMetricsService()
    run = uuid4()
    rows = _rows(_item(), SimpleNamespace(id=uuid4()), ["a", "b"], ["a"])
    output = service._metrics_output(run, rows)
    records = service._metric_records(uuid4(), run, output)
    tasks = [r for r in records if r.metric_name == "task_success"]
    assert {r.dimension for r in tasks} == {"OVERALL", "OVERALL_CATEGORY", "VARIANT", "CATEGORY"}
    for task in tasks:
        assert (task.value, task.numerator, task.denominator) == (0.5, 1, 2)
        assert task.details["details"]["unknown_count"] == 1
        assert task.details["details"]["missing_evidence_count"] == 1
        assert task.details["details"]["completeness"] == 0.5
    restored = _output_from_metric_rows(run, records)["overall"]
    assert restored["task_success"] == output["overall"]["task_success"]
    assert restored["answer_correctness"]["value"] == 1
    assert rows[1][0].observation["closed_evidence"]["verdict"] == "UNKNOWN"


@pytest.mark.parametrize(
    "second,expected,known",
    [(["a", "b"], 1, 2), (["other"], 0.5, 2), (["a"], 0.5, 1), (None, 0.5, 1)],
)
def test_closed_repetitions_and_paired_comparisons(second, expected, known):
    item = _item()
    baseline, candidate = SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())
    rows = _rows(item, baseline, ["a", "b"], second) + _rows(item, candidate, ["a"], None)
    service = EvaluationMetricsService()
    output = service._metrics_output(uuid4(), rows)
    score = output["variants"][str(baseline.id)]["task_success"]
    assert score["value"] == expected
    assert score["details"]["known_count"] == known
    unknown = output["variants"][str(candidate.id)]["task_success"]
    assert unknown["value"] is None and unknown["status"] == "NOT_AVAILABLE"
    assert unknown["denominator"] == 2 and unknown["details"]["completeness"] == 0
    overall = output["overall"]["task_success"]
    assert overall["denominator"] == 4 and overall["value"] == expected / 2
    assert overall["details"]["unknown_count"] == 4 - known
    assert service._paired_metric_values(rows, {}, baseline.id, candidate.id, "task_success") == [
        (expected, None)
    ]


def test_legacy_items_keep_their_known_only_mean_and_weight_in_mixed_scope():
    arm = SimpleNamespace(id=uuid4())
    legacy = _item()
    legacy.expected = {"answer": "two", "scoring_strategy": "EXACT_MATCH", "citations": []}
    rows = _rows(legacy, arm, None, None)
    rows[0][0].status = "SUCCEEDED"
    rows[0][0].observation = {"answer_hash": canonical_json_hash("two")}
    service = EvaluationMetricsService()
    before = service._metrics_output(uuid4(), rows)["overall"]["task_success"]
    assert before["value"] == 1 and before["denominator"] == 1
    assert "planned_count" not in before["details"]
    mixed = rows + _rows(_item(), arm, ["a", "b"], ["a"])
    assert service._metrics_output(uuid4(), mixed)["overall"]["task_success"]["value"] == 0.75
    assert service._metrics_output(uuid4(), rows)["overall"]["task_success"] == before


def test_partial_success_is_not_a_successful_dataset_item():
    rows = _rows(_item(), SimpleNamespace(id=uuid4()), ["a", "b"], ["a"])
    for case, _, _ in rows:
        case.cost_amount, case.cost_currency = 1, "CNY"
    metrics = EvaluationMetricsService()._metrics_output(uuid4(), rows)["overall"]
    assert metrics["cost_per_successful_dataset_item"]["value"] is None
    assert metrics["cost_per_successful_execution"]["value"] == "1"
