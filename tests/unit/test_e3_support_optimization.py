"""Unit tests for the E3 support-optimization scaffold."""

from __future__ import annotations

from benchmarks.experiments.e3_support_optimization import manifest, stats, taxonomy


def test_taxonomy_has_12_codes_and_strips_a11_a12():
    assert len(taxonomy.TAXONOMY) == 12
    codes = [row["code"] for row in taxonomy.TAXONOMY]
    assert codes == [f"A{i:02d}" for i in range(1, 13)]
    assert taxonomy.is_stripped("A11") and taxonomy.is_stripped("A12")
    assert not taxonomy.is_stripped("A03")
    assert taxonomy.validate_attribution({"primary": "A04", "secondary": ["A02"]})
    assert not taxonomy.validate_attribution({"primary": "A11"})


def test_manifest_is_frozen_strict_controlled_config():
    m = manifest.build_manifest(git_commit="abc123")
    assert m["model"] == "deepseek-v4.1-flash-1017"
    assert m["temperature"] == 0
    assert m["max_steps"] == 15 and m["repetitions"] == 3
    assert m["dataset_version"] == "e0-support-oracle-v1"
    assert m["git_commit"] == "abc123"
    assert len(m["prompt_hash"]) == 64 and len(m["tool_schema_hash"]) == 64
    assert set(m["candidate_registry"]) == {"B0", "B1", "B2", "B3", "B4", "B5"}


def test_paired_statistics():
    base = [1, 0, 0, 1, 1]
    cand = [1, 1, 0, 1, 0]
    w = stats.win_loss_tie(base, cand)
    assert w == {"win": 1, "loss": 1, "tie": 3}
    assert stats.mcnemar_exact(base, cand)["p_value"] == 1.0
    assert stats.pass_hat_k([[1, 1, 1], [1, 0, 1], [0, 0, 0]]) == round(1 / 3, 4) or \
        abs(stats.pass_hat_k([[1, 1, 1], [1, 0, 1], [0, 0, 0]]) - 1 / 3) < 1e-9
    assert stats.pass_at_k([[1, 1, 1], [1, 0, 1], [0, 0, 0]]) == round(2 / 3, 4) or \
        abs(stats.pass_at_k([[1, 1, 1], [1, 0, 1], [0, 0, 0]]) - 2 / 3) < 1e-9
    ci = stats.paired_bootstrap_ci(base, cand, n_boot=200)
    assert ci["ci_low"] <= ci["delta"] <= ci["ci_high"]
    assert stats.cost_per_success(1.5, 3) == 0.5
    assert stats.cost_per_success(1.5, 0) is None
