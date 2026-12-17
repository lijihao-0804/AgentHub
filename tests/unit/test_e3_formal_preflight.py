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
                "request_options": {"seed": 7},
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
        "prior_holdout_exposure_count": 0,
    }
    run_plan = {"split": "HOLDOUT", "repetitions": 3, "total_cost_cny": "29.99"}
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
            "total_cost_cny": "29.99",
        },
    }


def test_preflight_accepts_model_and_generation_values_when_arms_match():
    manifest, arms, dataset, run_plan = _valid_inputs()
    manifest.update({"model": "deepseek-chat", "temperature": 0.2, "max_steps": 8})
    for arm in arms.values():
        arm["resolved_parameters"].update(
            {"model": "deepseek-chat", "temperature": "0.2", "max_steps": 8}
        )
        arm["pricing"].update({"currency": "USD", "model": "deepseek-chat"})

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert result["ok"] is True


def test_preflight_rejects_different_baseline_and_candidate_parameters():
    manifest, arms, dataset, run_plan = _valid_inputs()
    arms["B4"]["resolved_parameters"]["max_tokens"] = 4096

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert "ARM_PARAMETER_MISMATCH" in _codes(result)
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


def test_preflight_accepts_same_output_cap_and_thinking_values_on_both_arms():
    manifest, arms, dataset, run_plan = _valid_inputs()
    for arm in arms.values():
        arm["resolved_parameters"].update({"max_tokens": 2048, "enable_thinking": True})

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert result["ok"] is True


def test_preflight_rejects_arm_mismatch_without_echoing_observed_value():
    manifest, arms, dataset, run_plan = _valid_inputs()
    arms["B4"]["resolved_parameters"]["temperature"] = "sensitive-unexpected-value"

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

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


def test_preflight_accepts_provider_when_arm_parameters_match():
    manifest, arms, dataset, run_plan = _valid_inputs()
    arms["B0"]["resolved_parameters"]["provider"] = "deepseek"
    arms["B0"]["pricing"]["provider"] = "deepseek"

    arms["B4"]["resolved_parameters"]["provider"] = "deepseek"
    arms["B4"]["pricing"]["provider"] = "deepseek"
    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)
    assert result["ok"] is True


def test_preflight_rejects_missing_or_nonzero_prior_holdout_exposure():
    for value in (None, 1):
        manifest, arms, dataset, run_plan = _valid_inputs()
        if value is None:
            dataset.pop("prior_holdout_exposure_count")
        else:
            dataset["prior_holdout_exposure_count"] = value
        result = preflight_formal_protocol(manifest, arms, dataset, run_plan)
        assert "HOLDOUT_PREVIOUSLY_EXPOSED_OR_UNKNOWN" in _codes(result)
        assert result["ok"] is False


def test_preflight_enforces_single_experiment_cny_budget():
    manifest, arms, dataset, run_plan = _valid_inputs()
    run_plan["total_cost_cny"] = "30.0001"

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert "EXPERIMENT_COST_LIMIT_EXCEEDED" in _codes(result)
    assert result["ok"] is False


def test_preflight_rejects_candidate_not_frozen_in_manifest():
    manifest, arms, dataset, run_plan = _valid_inputs()
    manifest["holdout_candidate"] = "unknown-candidate"
    arms = {"B0": arms["B0"], "unknown-candidate": arms["B4"]}

    result = preflight_formal_protocol(manifest, arms, dataset, run_plan)

    assert "INVALID_HOLDOUT_CANDIDATE" in _codes(result)
    assert result["ok"] is False
