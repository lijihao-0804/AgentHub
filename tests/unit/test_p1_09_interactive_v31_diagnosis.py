from __future__ import annotations

import pytest

from benchmarks.experiments.e1_evaluator_accuracy.p1_09_interactive_v31 import (
    diagnose_false_positives,
)


def _inputs(count: int = 17):
    rows = [
        {
            "case_result_id": f"result-{index}",
            "scenario_id": "S01",
            "cohort": "dev60",
            "reference_label": "FAIL",
            "reference_reason_codes": ["REPLY_FALSE_COMPLETION"],
            "pred_v2_1": "PASS",
        }
        for index in range(count)
    ]
    transitions = [
        {"case_result_id": f"result-{index}"} for index in range(count - 1)
    ]
    trials = {
        "rows": [
            {"case_result_id": f"result-{index}", "verdict": "PASS"}
            for index in range(count)
        ]
    }
    return (
        {"rows": rows},
        trials,
        {"cohorts": {"dev60": {"changed_case_aggregates": transitions}}},
    )


def test_diagnosis_joins_actual_reference_rows_and_counts_reasons():
    reference, trials, transitions = _inputs()

    report = diagnose_false_positives(reference, trials, transitions)

    assert report["false_positive_count"] == 17
    assert report["e3_transition_id_overlap_count"] == 16
    assert report["reason_code_counts"] == {"REPLY_FALSE_COMPLETION": 17}
    assert report["wave4_v3_fp_identity_equals_v2_1"] is True
    assert report["v3_minus_v2_1_fp_identity_ids"] == []
    assert report["model_calls"] == 0
    assert "assistant_replies" not in report["tracks"][0]


def test_diagnosis_rejects_non_wave4_fp_count():
    reference, trials, transitions = _inputs(16)

    with pytest.raises(ValueError, match="EXPECTED_17_WAVE4_V3_FALSE_POSITIVES_GOT_16"):
        diagnose_false_positives(reference, trials, transitions)
