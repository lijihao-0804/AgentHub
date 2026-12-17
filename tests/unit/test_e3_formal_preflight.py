from __future__ import annotations

from copy import deepcopy

from benchmarks.experiments.e3_support_optimization.manifest import build_manifest
from benchmarks.experiments.e3_support_optimization.preflight import preflight_formal_protocol


def _valid_inputs(candidate_label="B4"):
    manifest = build_manifest(git_commit="a" * 40)
    manifest["holdout_candidate"] = candidate_label
    model = manifest["model"]
    arms = {
        label: {
            "resolved_parameters": {
                "provider": "openai-compatible",
                "model": model,
                "temperature": "0",
                "max_steps": 15,
                "max_tokens": manifest["max_tokens"],
                "enable_thinking": False,
            },
            "pricing": {
                "currency": "CNY",
                "provider": "openai-compatible",
                "model": model,
                "input_price_per_1m": "2",
                "output_price_per_1m": "8",
                "cached_input_price_per_1m": None,
            },
        }
        for label in ("B0", candidate_label)
    }
    dataset = {
        "status": "PUBLISHED",
        "dataset_version_id": "fixture-version-id",
        "content_hash": "b" * 64,
        "split_counts": {"DEV": 0, "HOLDOUT": 60},
    }
    run_plan = {"split": "HOLDOUT", "repetitions": 3}
    return manifest, arms, dataset, run_plan


def _codes(result):
    return {error["code"] for error in result["errors"]}


def test_formal_e3b_metadata_passes_offline_preflight():
    manifest, arms, dataset, run_plan = _valid_inputs()
    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert result == {
        "ok": True,
        "errors": [],
        "summary": {
            "arms": ["B0", "B4"],
            "currency": "CNY",
            "selected_split": "HOLDOUT",
            "holdout_items": 60,
            "repetitions": 3,
        },
    }


def test_preflight_rejects_val24_model_and_pricing_configuration():
    manifest, arms, dataset, run_plan = _valid_inputs()
    manifest.update({"model": "deepseek-chat", "temperature": 0.2, "max_steps": 8})
    for arm in arms.values():
        arm["resolved_parameters"].update(
            {"model": "deepseek-chat", "temperature": "0.2", "max_steps": 8}
        )
        arm["pricing"].update({"currency": "USD", "model": "deepseek-chat"})

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert {"MANIFEST_MISMATCH", "CURRENCY_NOT_CNY"} <= _codes(result)
    assert result["ok"] is False
    assert "deepseek-chat" not in str(result["errors"])
    assert "USD" not in str(result["errors"])


def test_preflight_rejects_different_baseline_and_candidate_parameters_and_prices():
    manifest, arms, dataset, run_plan = _valid_inputs()
    arms["B4"]["resolved_parameters"]["max_tokens"] = 4096
    arms["B4"]["pricing"]["output_price_per_1m"] = "9"

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert "ARM_PARAMETER_MISMATCH" in _codes(result)
    assert "ARM_PRICING_MISMATCH" in _codes(result)
    assert result["ok"] is False


def test_preflight_rejects_wrong_holdout_split_count_and_repetition():
    manifest, arms, dataset, run_plan = _valid_inputs()
    run_plan["split"] = "DEV"
    dataset["split_counts"] = {"DEV": 60, "HOLDOUT": 0}
    run_plan["repetitions"] = 1

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert {"SPLIT_MISMATCH", "HOLDOUT_COUNT_OUT_OF_RANGE", "REPETITIONS_MISMATCH"} <= _codes(
        result
    )
    assert result["ok"] is False


def test_preflight_rejects_same_wrong_output_cap_or_thinking_on_both_arms():
    manifest, arms, dataset, run_plan = _valid_inputs()
    for arm in arms.values():
        arm["resolved_parameters"].update({"max_tokens": 2048, "enable_thinking": True})

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert {"PARAMETER_MISMATCH", "THINKING_MODE_MISMATCH"} <= _codes(result)


def test_preflight_rejects_arm_mismatch_without_echoing_observed_value():
    manifest, arms, dataset, run_plan = _valid_inputs()
    arms["B4"]["resolved_parameters"]["temperature"] = "sensitive-unexpected-value"

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert "PARAMETER_MISMATCH" in _codes(result)
    assert "ARM_PARAMETER_MISMATCH" in _codes(result)
    assert "sensitive-unexpected-value" not in str(result["errors"])


def test_preflight_does_not_mutate_inputs():
    manifest, arms, dataset, run_plan = _valid_inputs()
    before = deepcopy((manifest, arms, dataset, run_plan))

    preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert (manifest, arms, dataset, run_plan) == before


def test_preflight_accepts_a_frozen_candidate_from_the_manifest():
    manifest, arms, dataset, run_plan = _valid_inputs(candidate_label="B2")

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert result["ok"] is True
    assert result["summary"]["arms"] == ["B0", "B2"]


def test_preflight_rejects_unverified_provider():
    manifest, arms, dataset, run_plan = _valid_inputs()
    arms["B0"]["resolved_parameters"]["provider"] = "deepseek"
    arms["B0"]["pricing"]["provider"] = "deepseek"

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert "PROVIDER_NOT_ALLOWED" in _codes(result)
    assert "deepseek" not in str(result["errors"])


def test_preflight_rejects_candidate_not_frozen_in_manifest():
    manifest, arms, dataset, run_plan = _valid_inputs()
    manifest["holdout_candidate"] = "unknown-candidate"
    arms = {"B0": arms["B0"], "unknown-candidate": arms["B4"]}

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert "INVALID_HOLDOUT_CANDIDATE" in _codes(result)
    assert result["ok"] is False
