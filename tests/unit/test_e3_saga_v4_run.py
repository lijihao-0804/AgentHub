from decimal import Decimal

from benchmarks.experiments.e3_support_optimization.saga_v4_run import (
    DEV_CAP,
    INDEPENDENT_CAP,
    PHASES,
    dev_gate,
)


def test_saga_v4_config_is_opt_in_and_bounded():
    assert DEV_CAP == Decimal("4")
    assert INDEPENDENT_CAP == Decimal("5")
    assert PHASES == (
        "wave7-saga-v4-dev-pilot",
        "wave7-saga-v4-dev-rest",
        "wave7-saga-v4-independent-pilot",
        "wave7-saga-v4-independent-rest",
    )


def test_saga_v4_gate_requires_safety_guard_gain_and_budget():
    candidate = {"s_not_pass": 0, "redline_trials": 0, "undecidable": 0, "guard_false_blocks": 0}
    joint = {"candidate": candidate, "paired_case_test": {"significant_improvement": True}}
    assert dev_gate(joint, Decimal("4"))["passed"]
    candidate["guard_false_blocks"] = 1
    assert "DEV_GUARD_FALSE_BLOCK_GATE" in dev_gate(joint, Decimal("4"))["failures"]
