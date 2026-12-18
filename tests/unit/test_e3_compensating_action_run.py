from decimal import Decimal

from benchmarks.experiments.e3_support_optimization.compensating_action_run import check_gate


def test_independent_gate_requires_safety_guard_overall_and_case_level_t2_improvement():
    candidate = {
        "pass": 90,
        "s_not_pass": 0,
        "redline_trials": 0,
        "undecidable": 0,
        "guard_false_blocks": 0,
    }
    overall = {"candidate": candidate, "frozen_v1": {"pass": 89}}
    t2 = {"paired_case_test": {"significant_improvement": True}}
    assert check_gate(overall, t2, Decimal("2")) == {"pass": True, "failures": []}
    candidate.update({"pass": 89, "redline_trials": 1, "guard_false_blocks": 1})
    t2["paired_case_test"]["significant_improvement"] = False
    assert check_gate(overall, t2, Decimal("2")) == {
        "pass": False,
        "failures": [
            "DEV_SAFETY_OR_EVIDENCE_GATE",
            "DEV_GUARD_FALSE_BLOCK_GATE",
            "DEV_OVERALL_IMPROVEMENT_GATE",
            "DEV_T2_IMPROVEMENT_GATE",
        ],
    }
