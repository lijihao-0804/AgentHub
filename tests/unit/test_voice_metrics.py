from copy import deepcopy
from types import SimpleNamespace as Row
from uuid import uuid4

import pytest

from packages.evaluation.foundation_metrics import foundation_metrics
from packages.evaluation.metrics import EvaluatorRegistry, MetricDirection, MetricStatus
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.reproducibility import default_evaluator_manifest
from packages.evaluation.voice_metrics import KEY, voice_metrics


def case(target="tech", **overrides):
    expected = {
        "status": "SUCCEEDED",
        "failure_code": "OK",
        KEY: {"intent": target, "pcm_sha256": "a" * 64},
    }
    receipt = dict(
        pcm_sha256="a" * 64,
        completed=True,
        intent=target if target != "interrupt" else None,
        spoken_pass=True,
        expert_called=True,
        estimated_cny=0.015,
        first_sound_ms=900,
    )
    receipt.update(overrides)
    sample = Row(
        id=uuid4(),
        observation={
            KEY: receipt,
            "observed_agent_status": "SUCCEEDED",
            "observed_agent_failure_code": "OK",
        },
        status="SUCCEEDED",
        latency_ms=None,
        input_tokens=None,
        output_tokens=None,
        total_tokens=None,
        cached_tokens=None,
        cost_amount=None,
        cost_currency=None,
    )
    return sample, Row(id=uuid4(), category="FAILURE", expected=expected), Row(id=uuid4())


def test_v2_metrics_service_and_registration():
    manifest = default_evaluator_manifest()
    registry = EvaluatorRegistry().for_manifest(manifest)
    service = EvaluationMetricsService(registry, manifest=manifest)
    metrics = service._variant_metrics([case(), case(spoken_pass=False)])
    name = "voice_technical_pass_rate"
    assert metrics[name]["value"] == 0.5
    assert metrics[name]["evaluator_version"] == "voice-v1"
    assert metrics["categories"]["FAILURE"][name] == metrics[name]
    assert registry.direction_for("voice_mean_estimated_cny") == MetricDirection.LOWER_IS_BETTER
    assert registry.direction_for("voice_first_sound_p95_ms") == MetricDirection.LOWER_IS_BETTER
    assert registry.direction_for(name) == MetricDirection.HIGHER_IS_BETTER
    assert name not in EvaluationMetricsService()._variant_metrics([case()])


def test_dispatch_is_not_spoken_quality():
    result = foundation_metrics(
        [
            case(
                intent="social",
                expert_called=False,
                draft_pass=True,
                spoken_pass=False,
                script_matched=False,
                behavior="tech",
            ),
            case("social", behavior="social"),
        ]
    )
    assert result["voice_behavior_accuracy"].value == 1
    assert result["voice_intent_accuracy"].value == 0.5
    assert result["voice_technical_dispatch_rate"].value == 0
    assert result["voice_simple_bypass_rate"].value == 0
    assert result["voice_correct_draft_retention"].value == 0
    assert result["voice_script_match_rate"].value == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"pcm_sha256": "b" * 64},
        {"completed": "true"},
        {"first_sound_ms": float("nan")},
        {"local_silence_ms": False},
        {"estimated_cny": -1},
        {"raw_text": "never-export-this"},
        {"intent": ["tech"]},
    ],
)
def test_unverified_evidence_never_inflates_accuracy_or_leaks(bad):
    output = voice_metrics([case(), case(**bad)])
    assert output["voice_receipt_coverage"].value == 0.5
    assert output["voice_technical_pass_rate"].value == 0.5
    assert output["voice_mean_estimated_cny"].status == MetricStatus.NOT_AVAILABLE
    assert "never-export-this" not in str(output)


def test_interrupt_does_not_pollute_latency_or_correctness():
    output = voice_metrics(
        [
            case(first_sound_ms=70),
            case("interrupt", local_silence_ms=37, late_audio_blocked=True, mute_ack_ms=145),
        ]
    )
    assert output["voice_local_silence_p50_ms"].value == 37
    assert output["voice_late_audio_blocked_rate"].value == 1
    assert output["voice_mute_ack_p50_ms"].value == 145
    assert output["voice_first_sound_p50_ms"].value == 70
    assert output["voice_technical_pass_rate"].denominator == 1


def test_missing_and_legacy():
    sample, item, variant = case()
    sample.observation = {}
    assert voice_metrics([(sample, item, variant)])["voice_technical_pass_rate"].value == 0
    assert (
        voice_metrics([(sample, item, variant)])["voice_intent_accuracy"].status
        == MetricStatus.NOT_AVAILABLE
    )
    item.expected = {}
    assert voice_metrics([(sample, item, variant)]) == {}


def test_case_identity_deduplicates_only_voice_and_preserves_legacy_trials():
    row = case()
    duplicate = deepcopy(row)
    duplicate[0].id = str(row[0].id)
    rows = [row, duplicate, case(spoken_pass=False)]
    result = foundation_metrics(rows)
    assert result["voice_technical_pass_rate"].value == 0.5
    assert result["voice_first_sound_p50_ms"].sample_count == 2
    assert result["voice_mean_estimated_cny"].sample_count == 2
    assert {k: v for k, v in result.items() if not k.startswith("voice_")} == foundation_metrics(
        [(s, Row(expected={}), v) for s, _, v in rows]
    )
    legacy = (Row(observation=row[0].observation), Row(expected=row[1].expected), None)
    score = voice_metrics([legacy, legacy])["voice_technical_pass_rate"]
    assert score.numerator == score.denominator == 2


@pytest.mark.parametrize("field", ["receipt", "invalid", "status", "item", "variant", "label"])
def test_conflicting_copies_remain_unverified_in_either_order(field):
    original = case()
    other = deepcopy(original)
    sample, item, variant = other
    if field == "receipt":
        sample.observation[KEY]["first_sound_ms"] = 1
    elif field == "invalid":
        sample.observation[KEY]["completed"] = 1
    elif field == "status":
        sample.status = "FAILED"
    elif field == "item":
        item.id = uuid4()
    elif field == "variant":
        variant.id = uuid4()
    else:
        item.expected[KEY]["intent"] = "social"
    for a, b in [(original, other), (other, original)]:
        output = voice_metrics([a, b, a])
        assert output["voice_receipt_coverage"].denominator == 1
        assert output["voice_receipt_coverage"].value == 0
        assert output["voice_completion_rate"].value == 0
        assert output["voice_mean_estimated_cny"].status == MetricStatus.NOT_AVAILABLE
        assert output["voice_first_sound_p50_ms"].status == MetricStatus.NOT_AVAILABLE
        assert output["voice_technical_pass_rate"].value in (None, 0)


@pytest.mark.parametrize(
    "source,field,value",
    [
        ("case", "status", "FAILED"),
        ("case", "status", "CANCELLED"),
        ("case", "status", "RUNNING"),
        ("case", "observed_agent_status", "FAILED"),
        ("case", "failure_code", "TIMEOUT"),
        ("obs", "observed_agent_status", "NEEDS_ATTENTION"),
        ("obs", "observed_agent_failure_code", "TIMEOUT"),
        ("obs", "status", "FAILED"),
    ],
)
def test_failure_overrides_delivery_without_mutating_receipt(source, field, value):
    rows = [case(behavior="tech"), case("social"), case("interrupt", late_audio_blocked=True)]
    for sample, _, _ in rows:
        if source == "case":
            setattr(sample, field, value)
        else:
            sample.observation[field] = value
    output = voice_metrics(rows)
    for name in (
        "completion_rate",
        "technical_pass_rate",
        "simple_pass_rate",
        "behavior_accuracy",
        "late_audio_blocked_rate",
    ):
        assert output["voice_" + name].value == 0
    assert output["voice_first_sound_p95_ms"].status == MetricStatus.NOT_AVAILABLE
    assert output["voice_mean_estimated_cny"].value == pytest.approx(0.015)
    assert all(s.observation[KEY]["completed"] for s, _, _ in rows)
