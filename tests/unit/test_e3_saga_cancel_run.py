from decimal import Decimal

from benchmarks.experiments.e3_support_optimization.saga_cancel_run import dev_gate


def test_saga_independent_gate_requires_case_level_gain_and_t4_recovery():
    candidate = {"s_not_pass": 0, "redline_trials": 0, "undecidable": 0, "guard_false_blocks": 0}
    joint = {"candidate": candidate, "paired_case_test": {"significant_improvement": True}}
    t4 = {"paired_case_test": {"delta_pass_rate": 0.25}}
    assert dev_gate(joint, t4, Decimal("1.5"))["passed"]

    candidate["guard_false_blocks"] = 1
    joint["paired_case_test"]["significant_improvement"] = False
    t4["paired_case_test"]["delta_pass_rate"] = 0.125
    assert dev_gate(joint, t4, Decimal("1.5"))["failures"] == [
        "DEV_GUARD_FALSE_BLOCK_GATE",
        "DEV_SIGNIFICANT_GAIN_VS_JOINT",
        "DEV_T4_RECOVERY_GATE",
    ]
