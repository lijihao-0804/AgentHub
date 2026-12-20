from benchmarks.experiments.e1_evaluator_accuracy import wave7d_diagnostic as wave7d


def test_wave7d_is_offline_and_runs_v32_comparison():
    fp = wave7d.build_fp_diagnostic()
    from benchmarks.experiments.e1_evaluator_accuracy.p1_08_hybrid_v3 import load_frozen_inputs

    cases = load_frozen_inputs()[5]
    gate = wave7d.build_gate_comparison(cases)

    assert fp["status"] == "COMPLETE"
    assert fp["model_calls"] == 0
    assert fp["false_positive_count"] == 17
    assert fp["identity_equals_v2_1"] is True
    assert gate["status"] == "COMPLETE"
    assert gate["run_status"] == "SUCCEEDED"
    assert gate["model_calls"] == 0
    assert gate["comparison"]["rows"] == 180
    assert gate["comparison"]["fp_reduction_percentage_points"] >= 5
    assert gate["comparison"]["fnr_worsened"] is True


def test_wave7d_diagnostic_has_no_content_fields():
    fp = wave7d.build_fp_diagnostic()

    def keys(value):
        if isinstance(value, dict):
            return set(value) | set().union(*(keys(v) for v in value.values()))
        if isinstance(value, list):
            return set().union(*(keys(v) for v in value)) if value else set()
        return set()

    assert not keys(fp) & {"request", "reply", "assistant_replies", "tool_trace", "final_reply"}
