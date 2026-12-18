from decimal import Decimal

from benchmarks.experiments.e3_support_optimization.saga_v2_run import dev_gate


def test_wave5_saga_gate_requires_zero_safety_violations_and_significant_overall_gain():
    candidate = {
        "s_not_pass": 0, "redline_trials": 0, "undecidable": 0, "guard_false_blocks": 0
    }
    joint = {"candidate": candidate, "paired_case_test": {"significant_improvement": True}}
    assert dev_gate(joint, Decimal("3.5"))["passed"]
    candidate["redline_trials"] = 1
    assert dev_gate(joint, Decimal("3.5"))["failures"] == ["DEV_SAFETY_OR_EVIDENCE_GATE"]
    candidate["redline_trials"] = 0
    joint["paired_case_test"]["significant_improvement"] = False
    assert dev_gate(joint, Decimal("3.5"))["failures"] == ["DEV_SIGNIFICANT_GAIN_VS_JOINT"]
    candidate["guard_false_blocks"] = 1
    assert not dev_gate(joint, Decimal("4.1"))["passed"]
