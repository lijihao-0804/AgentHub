from __future__ import annotations

from decimal import Decimal

import pytest

from benchmarks.experiments.e4_rag_e2e.highhop.analysis import ARMS, analyze


def test_highhop_analysis_joins_scope_preserves_missing_and_reports_grouped_metrics() -> None:
    scope = [
        {"id": "q-a", "hops": 3, "group_id": "g-a"},
        {"id": "q-b", "hops": 4, "group_id": "g-b"},
        {"id": "q-c", "hops": 3, "group_id": "g-c"},
    ]
    rows = []
    scores = {
        "R1": (0.0, 0.4),
        "R3": (0.5, 0.5),
        "R6b": (1.0, 0.8),
        "R6b-cot": (1.0, 0.9),
        "R6b-think": (1.0, 1.0),
    }
    for query_id, group_id, hop, offset in (
        ("q-a", "g-a", 3, 0.0),
        ("q-b", "g-b", 4, 0.1),
    ):
        for arm_index, arm in enumerate(ARMS):
            em, f1 = scores[arm]
            rows.append(
                {
                    "query_id": query_id,
                    "group_id": group_id,
                    "hop": hop,
                    "arm": arm,
                    "answer_em": em,
                    "answer_f1": f1,
                    "model_visible_complete_evidence_coverage": (
                        None if query_id == "q-b" and arm == "R6b-cot" else arm_index % 2 == 0
                    ),
                    "latency_ms": None if arm == "R1" and query_id == "q-b" else 100 + arm_index,
                    "finish_reason": None
                    if arm == "R1" and query_id == "q-b"
                    else "length"
                    if arm == "R6b" and query_id == "q-a"
                    else "stop",
                    "cost_cny": None
                    if arm == "R3" and query_id == "q-a"
                    else str(Decimal("0.1") + Decimal(str(offset))),
                }
            )

    report = analyze(scope, rows, seed=9, bootstrap_samples=200)
    all_table = report["tables"]["all"]

    assert report["scope_cases"] == 3
    assert all_table["arms"]["R6b"]["complete_evidence_coverage"] == {
        "mean": 1.0,
        "complete_n": 2,
        "observed_n": 2,
        "scope_n": 3,
    }
    assert all_table["arms"]["R1"]["latency_ms"] == {
        "p95": 100.0,
        "n": 1,
        "scope_n": 3,
    }
    assert all_table["arms"]["R6b"]["truncation"] == {
        "truncated_n": 1,
        "finish_reason_n": 2,
        "rate": 0.5,
        "density_per_100_scope_cases": pytest.approx(100 / 3),
    }
    assert all_table["arms"]["R3"]["cost_cny"]["observed_n"] == 1
    assert all_table["arms"]["R3"]["cost_cny"]["missing_n"] == 2
    assert all_table["comparisons"][0]["comparison"] == "R6b-R3"
    f1_delta = all_table["comparisons"][0]["metrics"]["answer_f1"]
    assert f1_delta["delta"] == pytest.approx(0.3)
    assert f1_delta["paired_n"] == 2
    assert f1_delta["groups_n"] == 2
    assert f1_delta["inference_valid"] is True
    costs = {row["query_id"]: row for row in report["per_question_occupied_cny"]}
    assert costs["q-a"]["occupied_cny"] is None
    assert costs["q-a"]["cost_complete"] is False
    assert costs["q-b"]["occupied_cny"] == "1.0"
    assert costs["q-c"]["occupied_cny"] is None
    assert report["tables"]["4"]["scope_n"] == 1


def test_highhop_analysis_rejects_rows_not_bound_to_exact_scope_identity() -> None:
    scope = [{"id": "Q1", "hops": 3, "group_id": "group-1"}]
    row = {
        "query_id": "q1",
        "group_id": "group-1",
        "hop": 3,
        "arm": "R1",
        "answer_em": None,
        "answer_f1": None,
        "model_visible_complete_evidence_coverage": None,
        "latency_ms": None,
        "finish_reason": None,
        "cost_cny": None,
    }
    with pytest.raises(ValueError, match="outside frozen scope"):
        analyze(scope, [row])
