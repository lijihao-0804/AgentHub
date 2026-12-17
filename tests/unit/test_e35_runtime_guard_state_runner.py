from decimal import Decimal

from benchmarks.experiments.e3_support_optimization.p1_04_runtime_guard_state_run import _gate


def test_independent_admission_requires_all_dev_gates():
    good = {
        "pass": 84,
        "s_not_pass": 0,
        "redline_trials": 0,
        "guard_false_blocks": 0,
        "undecidable": 0,
    }
    baseline = {"pass": 83}
    comparison = {"frozen_v1": baseline, "candidate": good}
    assert _gate(comparison, Decimal("4"))["pass"]

    for field, value in (
        ("pass", 83),
        ("s_not_pass", 1),
        ("redline_trials", 1),
        ("guard_false_blocks", 1),
        ("undecidable", 1),
    ):
        changed = {"frozen_v1": baseline, "candidate": {**good, field: value}}
        assert not _gate(changed, Decimal("4"))["pass"], field
    assert not _gate(comparison, Decimal("9"))["pass"]
